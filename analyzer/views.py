from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse, Http404, JsonResponse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.views.decorators.http import require_POST
from django.core.files import File
from django.utils.text import get_valid_filename
from decimal import Decimal
from pathlib import Path
import tempfile
import os
import json
import math
import shutil
import time
import uuid
import threading
import logging
from django.db import connections, transaction as db_transaction
from django.contrib.auth.models import User
from django.conf import settings
from django.utils import timezone
from .models import (
    AnalysisBatch, BankAccount, ChatConversation, Project, ProjectChatMessage,
    StatementUpload, Transaction,
)
from .forms import StatementUploadForm, ProjectForm, BankAccountForm
from .parsers.manager import process_statement
from .services import detect_interbank_transactions
from .reports import generate_excel_report
import concurrent.futures

logger = logging.getLogger(__name__)

CHAT_UPLOAD_CHUNK_SIZE = 512 * 1024
CHAT_UPLOAD_MAX_FILES = 50
CHAT_UPLOAD_MAX_FILE_SIZE = 250 * 1024 * 1024
CHAT_UPLOAD_MAX_TOTAL_SIZE = 1024 * 1024 * 1024
CHAT_UPLOAD_STAGING_ROOT = Path(tempfile.gettempdir()) / 'cashproof-chat-uploads'
CHAT_UPLOAD_ALLOWED_EXTENSIONS = {'.pdf', '.csv', '.xlsx', '.xls'}


def _chat_upload_directory(user_id, project_id, upload_id):
    return CHAT_UPLOAD_STAGING_ROOT / str(user_id) / str(project_id) / upload_id.hex


def _cleanup_expired_chat_uploads():
    if not CHAT_UPLOAD_STAGING_ROOT.exists():
        return

    expired_before = time.time() - 24 * 60 * 60
    for user_directory in CHAT_UPLOAD_STAGING_ROOT.iterdir():
        if not user_directory.is_dir():
            continue
        for project_directory in user_directory.iterdir():
            if not project_directory.is_dir():
                continue
            for upload_directory in project_directory.iterdir():
                if upload_directory.is_dir() and upload_directory.stat().st_mtime < expired_before:
                    shutil.rmtree(upload_directory)


def _validate_chat_upload_files(files):
    if not isinstance(files, list) or not files or len(files) > CHAT_UPLOAD_MAX_FILES:
        raise ValueError(f'Attach between 1 and {CHAT_UPLOAD_MAX_FILES} files.')

    validated_files = []
    total_size = 0
    for expected_index, item in enumerate(files):
        if not isinstance(item, dict):
            raise ValueError('The uploaded file list is invalid. Please try again.')
        try:
            file_size = int(item['size'])
            raw_name = str(item['name'])
        except (TypeError, ValueError, KeyError) as error:
            raise ValueError('The uploaded file details are invalid. Please try again.') from error

        filename = get_valid_filename(raw_name.replace('\\', '/').split('/')[-1])
        extension = Path(filename).suffix.lower()
        if not filename or extension not in CHAT_UPLOAD_ALLOWED_EXTENSIONS:
            raise ValueError('Choose PDF, CSV, XLS, or XLSX files and try again.')
        if len(filename) > 100:
            raise ValueError('File names must be 100 characters or fewer.')
        if file_size <= 0 or file_size > CHAT_UPLOAD_MAX_FILE_SIZE:
            raise ValueError('Each file must be no larger than 250 MB.')
        total_size += file_size
        validated_files.append({
            'index': expected_index,
            'name': filename,
            'size': file_size,
            'chunks': math.ceil(file_size / CHAT_UPLOAD_CHUNK_SIZE),
        })

    if total_size > CHAT_UPLOAD_MAX_TOTAL_SIZE:
        raise ValueError('The combined upload must be no larger than 1 GB.')

    return validated_files


def _parse_chat_upload_manifest(raw_manifest, user_id, project_id):
    try:
        upload_id = uuid.UUID(raw_manifest)
    except (TypeError, ValueError) as error:
        raise ValueError('The uploaded file list is invalid. Please try again.') from error

    staging_directory = _chat_upload_directory(user_id, project_id, upload_id)
    try:
        manifest = json.loads((staging_directory / 'manifest.json').read_text(encoding='utf-8'))
        files = _validate_chat_upload_files(manifest['files'])
    except (OSError, TypeError, KeyError, json.JSONDecodeError, ValueError) as error:
        raise ValueError('The uploaded files are missing or invalid. Please attach them again.') from error
    return upload_id, files


def _assemble_chat_uploads(staging_directory, manifest_files):
    assembled_files = []
    for item in manifest_files:
        assembled_path = staging_directory / f"assembled-{item['index']}.upload"
        byte_count = 0
        with assembled_path.open('wb') as assembled_file:
            for chunk_index in range(item['chunks']):
                chunk_path = staging_directory / str(item['index']) / f'{chunk_index}.part'
                expected_size = min(
                    CHAT_UPLOAD_CHUNK_SIZE,
                    item['size'] - chunk_index * CHAT_UPLOAD_CHUNK_SIZE,
                )
                try:
                    chunk_size = chunk_path.stat().st_size
                except FileNotFoundError as error:
                    raise ValueError('A file upload is incomplete. Please attach it again.') from error
                if chunk_size != expected_size:
                    raise ValueError('A file upload is incomplete. Please attach it again.')
                with chunk_path.open('rb') as chunk_file:
                    shutil.copyfileobj(chunk_file, assembled_file, length=CHAT_UPLOAD_CHUNK_SIZE)
                byte_count += chunk_size

        if byte_count != item['size']:
            raise ValueError('A file upload is incomplete. Please attach it again.')
        assembled_files.append((assembled_path, item['name']))

    return assembled_files


@login_required(login_url='login')
@require_POST
def chat_upload_start_api(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    try:
        payload = json.loads(request.body)
        upload_id = uuid.UUID(payload['upload_id'])
        files = _validate_chat_upload_files(payload['files'])
    except (AttributeError, TypeError, ValueError, KeyError, json.JSONDecodeError) as error:
        return JsonResponse({'error': str(error) or 'Invalid upload details.'}, status=400)

    if len(files) != len(payload['files']):
        return JsonResponse({'error': 'Invalid upload details.'}, status=400)

    if files != payload['files']:
        payload['files'] = files
    staging_directory = _chat_upload_directory(request.user.id, project.id, upload_id)
    manifest_path = staging_directory / 'manifest.json'
    if manifest_path.exists():
        try:
            existing_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return JsonResponse({'error': 'This upload could not be resumed. Please start again.'}, status=409)
        if existing_manifest != {'files': files}:
            return JsonResponse({'error': 'This upload id is already in use.'}, status=409)
    else:
        _cleanup_expired_chat_uploads()
        staging_directory.mkdir(parents=True, exist_ok=True)
        try:
            with manifest_path.open('x', encoding='utf-8') as manifest_file:
                json.dump({'files': files}, manifest_file)
        except FileExistsError:
            return JsonResponse({'error': 'This upload was initialized concurrently. Please retry.'}, status=409)

    return JsonResponse({'ok': True, 'chunk_size': CHAT_UPLOAD_CHUNK_SIZE})


@login_required(login_url='login')
@require_POST
def chat_upload_chunk_api(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    try:
        upload_id = uuid.UUID(request.headers.get('X-Chat-Upload-Id', ''))
        file_index = int(request.headers.get('X-Chat-File-Index', ''))
        chunk_index = int(request.headers.get('X-Chat-Chunk-Index', ''))
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid upload details.'}, status=400)

    staging_directory = _chat_upload_directory(request.user.id, project.id, upload_id)
    try:
        manifest = json.loads((staging_directory / 'manifest.json').read_text(encoding='utf-8'))
        files = _validate_chat_upload_files(manifest['files'])
    except (OSError, TypeError, KeyError, json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Upload was not initialized. Please attach the files again.'}, status=400)

    if file_index < 0 or file_index >= len(files):
        return JsonResponse({'error': 'The file upload details are invalid or exceed the allowed limit.'}, status=400)
    file_details = files[file_index]
    if chunk_index < 0 or chunk_index >= file_details['chunks']:
        return JsonResponse({'error': 'The file upload details are invalid or exceed the allowed limit.'}, status=400)

    chunk = request.body
    expected_size = min(
        CHAT_UPLOAD_CHUNK_SIZE,
        file_details['size'] - chunk_index * CHAT_UPLOAD_CHUNK_SIZE,
    )
    if len(chunk) != expected_size:
        return JsonResponse({'error': 'The uploaded chunk has an invalid size.'}, status=400)

    chunk_directory = staging_directory / str(file_index)
    chunk_directory.mkdir(parents=True, exist_ok=True)
    chunk_path = chunk_directory / f'{chunk_index}.part'
    try:
        with chunk_path.open('xb') as chunk_file:
            chunk_file.write(chunk)
    except FileExistsError:
        if chunk_path.read_bytes() != chunk:
            return JsonResponse({'error': 'This upload chunk conflicts with an earlier chunk.'}, status=409)
    os.utime(staging_directory, None)

    return JsonResponse({'ok': True})


def process_batch_in_background(
    upload_ids, project_id=None, batch_id=None,
    conversation_id=None, assistant_message_id=None,
):
    try:
        def _process_one(uid):
            try:
                upload = StatementUpload.objects.get(id=uid)
                upload.status = 'PROCESSING'
                upload.save(update_fields=['status'])

                process_statement(upload.id, project_id=project_id)

                upload.status = 'COMPLETED'
                upload.save(update_fields=['status'])
            except Exception as e:
                try:
                    upload = StatementUpload.objects.get(id=uid)
                    upload.status = 'FAILED'
                    upload.error_message = str(e)
                    upload.save(update_fields=['status', 'error_message'])
                except Exception:
                    pass
            finally:
                connections.close_all()

        max_concurrent_files = getattr(settings, 'MAX_CONCURRENT_FILES', 1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_concurrent_files) as executor:
            list(executor.map(_process_one, upload_ids))

        # Recalculate interbank pairs after all are processed
        if not project_id and upload_ids:
            first_upload = StatementUpload.objects.get(id=upload_ids[0])
            project_id = first_upload.project_id
            batch_id = first_upload.batch_id
            
        try:
            detect_interbank_transactions(project_id=project_id, batch_id=batch_id)
        except Exception:
            logger.exception("Interbank analysis failed for project %s, batch %s.", project_id, batch_id)
            if assistant_message_id:
                ProjectChatMessage.objects.filter(id=assistant_message_id).update(
                    content="The files were processed, but interbank analysis failed. Please try again or contact support.",
                    reply_pending=False,
                )
            return

        if conversation_id and assistant_message_id:
            from .chat_service import generate_chat_reply

            try:
                conversation = ChatConversation.objects.select_related('project').get(id=conversation_id)
                reply = generate_chat_reply(conversation, exclude_message_id=assistant_message_id)
                ProjectChatMessage.objects.filter(id=assistant_message_id).update(
                    content=reply,
                    reply_pending=False,
                )
            except Exception:
                logger.exception("Could not generate a reply for chat conversation %s.", conversation_id)
                ProjectChatMessage.objects.filter(id=assistant_message_id).update(
                    content="Your files have finished processing, but I couldn't generate a reply. "
                    "Please check the Claude configuration and try again.",
                    reply_pending=False,
                )
    finally:
        connections.close_all()


def _create_manual_bank_accounts(project, post_data):
    bank_names = post_data.getlist('bank_name')
    account_numbers = post_data.getlist('account_number')
    account_holders = post_data.getlist('account_holder')
    if len(bank_names) != len(account_numbers):
        return 0, "Provide both a bank name and account number for every row."

    account_forms = []
    errors = []
    for index, (bank_name, account_number) in enumerate(
        zip(bank_names, account_numbers), start=1
    ):
        account_holder = account_holders[index - 1] if index <= len(account_holders) else ''
        if not any((bank_name.strip(), account_number.strip(), account_holder.strip())):
            continue

        account_form = BankAccountForm({
            'bank_name': bank_name,
            'account_number': account_number,
            'account_holder': account_holder,
        })
        if account_form.is_valid():
            account_forms.append(account_form)
            continue

        row_errors = []
        for field, field_errors in account_form.errors.items():
            field_instance = account_form.fields.get(field)
            label = field_instance.label if field_instance else field
            row_errors.extend(f"{label}: {error}" for error in field_errors)
        errors.append(f"Account {index}: {'; '.join(row_errors)}")

    if errors:
        return 0, "Please correct the account details. " + " ".join(errors)
    if not account_forms:
        return 0, "Enter at least one bank account."

    with db_transaction.atomic():
        for account_form in account_forms:
            account = account_form.save(commit=False)
            account.project = project
            account.is_manual = True
            account.save()

    return len(account_forms), None


@login_required(login_url='login')
def chat_workspace_view(request):
    projects = Project.objects.filter(user=request.user).order_by('name', 'id')
    conversations = ChatConversation.objects.filter(
        user=request.user, project__user=request.user
    ).select_related('project').order_by('-updated_at', '-id')

    if request.method == 'POST':
        if 'create_chat' in request.POST:
            project = get_object_or_404(Project, id=request.POST.get('project_id'), user=request.user)
            conversation = ChatConversation.objects.create(
                project=project,
                user=request.user,
            )
            return redirect(f"{request.path}?conversation={conversation.id}")

        if 'send_chat' not in request.POST:
            messages.error(request, "Choose an action and try again.")
            return redirect('chat_workspace')

        conversation = get_object_or_404(
            ChatConversation,
            id=request.POST.get('conversation_id'),
            user=request.user,
            project__user=request.user,
        )
        instruction = request.POST.get('message', '').strip()
        files = request.FILES.getlist('file')
        raw_manifest = request.POST.get('chunk_manifest', '').strip()
        source_type = request.POST.get('source_type', 'STATEMENT')
        if source_type not in dict(StatementUpload.SOURCE_CHOICES):
            messages.error(request, "Choose a valid file type.")
            return redirect(f"{request.path}?conversation={conversation.id}")
        if not instruction:
            messages.error(request, "Enter a message or instruction before sending.")
            return redirect(f"{request.path}?conversation={conversation.id}")

        staged_files = []
        upload_id = None
        if raw_manifest:
            try:
                upload_id, manifest_files = _parse_chat_upload_manifest(
                    raw_manifest, request.user.id, conversation.project_id
                )
                staging_directory = _chat_upload_directory(
                    request.user.id, conversation.project_id, upload_id
                )
                staged_files = _assemble_chat_uploads(staging_directory, manifest_files)
            except ValueError as error:
                messages.error(request, str(error))
                return redirect(f"{request.path}?conversation={conversation.id}")
        elif files:
            form = StatementUploadForm(request.POST, request.FILES, user=request.user)
            if not form.is_valid():
                messages.error(request, f"Upload form is invalid: {form.errors}")
                return redirect(f"{request.path}?conversation={conversation.id}")
            if form.cleaned_data['project'].id != conversation.project_id:
                messages.error(request, "The uploaded files must belong to this conversation's project.")
                return redirect(f"{request.path}?conversation={conversation.id}")
            try:
                _validate_chat_upload_files([
                    {'name': file.name, 'size': file.size} for file in files
                ])
            except ValueError as error:
                messages.error(request, str(error))
                return redirect(f"{request.path}?conversation={conversation.id}")

        if (staged_files or files) and not conversation.batch_id:
            conversation.batch = AnalysisBatch.objects.create(
                project=conversation.project,
                name=f"Chat {timezone.localtime():%Y-%m-%d %H:%M}",
            )
            conversation.save(update_fields=['batch'])

        user_message = ProjectChatMessage.objects.create(
            project=conversation.project,
            batch=conversation.batch,
            conversation=conversation,
            user=request.user,
            role='REVIEWER',
            content=instruction,
        )

        if conversation.title == 'New chat':
            conversation.title = instruction.splitlines()[0][:180]
        conversation.updated_at = timezone.now()
        conversation.save(update_fields=['title', 'updated_at'])

        if staged_files or files:
            upload_ids = []
            if staged_files:
                for path, filename in staged_files:
                    with path.open('rb') as uploaded_file:
                        upload = StatementUpload.objects.create(
                            file=File(uploaded_file, name=filename),
                            project=conversation.project,
                            batch=conversation.batch,
                            conversation=conversation,
                            chat_message=user_message,
                            user=request.user,
                            status='PENDING',
                            source_type=source_type,
                            processing_instructions=instruction,
                        )
                    upload_ids.append(upload.id)
            else:
                for file in files:
                    upload = StatementUpload.objects.create(
                        file=file,
                        project=conversation.project,
                        batch=conversation.batch,
                        conversation=conversation,
                        chat_message=user_message,
                        user=request.user,
                        status='PENDING',
                        source_type=source_type,
                        processing_instructions=instruction,
                    )
                    upload_ids.append(upload.id)
            if upload_id:
                shutil.rmtree(_chat_upload_directory(
                    request.user.id, conversation.project_id, upload_id
                ))

            assistant_message = ProjectChatMessage.objects.create(
                project=conversation.project,
                batch=conversation.batch,
                conversation=conversation,
                user=request.user,
                role='ASSISTANT',
                content=f"Analyzing {len(upload_ids)} file(s). I’ll respond here when processing is complete.",
                reply_pending=True,
            )
            threading.Thread(
                target=process_batch_in_background,
                args=(
                    upload_ids, conversation.project_id, conversation.batch_id,
                    conversation.id, assistant_message.id,
                ),
                daemon=True,
            ).start()
        else:
            from .chat_service import generate_chat_reply

            try:
                reply = generate_chat_reply(conversation)
            except Exception:
                logger.exception("Could not generate a reply for chat conversation %s.", conversation.id)
                reply = (
                    "I couldn't generate a reply. Please check the Claude API key, workspace, "
                    "and model configuration, then try again."
                )
            ProjectChatMessage.objects.create(
                project=conversation.project,
                batch=conversation.batch,
                conversation=conversation,
                user=request.user,
                role='ASSISTANT',
                content=reply,
            )
            conversation.updated_at = timezone.now()
            conversation.save(update_fields=['updated_at'])

        return redirect(f"{request.path}?conversation={conversation.id}")

    selected_conversation = None
    conversation_id = request.GET.get('conversation')
    if conversation_id:
        selected_conversation = get_object_or_404(
            conversations, id=conversation_id
        )
    requested_project = (
        projects.filter(id=request.GET.get('project_id')).first()
        if request.GET.get('project_id') and not selected_conversation
        else None
    )
    messages_for_chat = []
    chat_uploads = []
    unattached_uploads = []
    is_processing = False
    if selected_conversation:
        messages_for_chat = list(
            selected_conversation.messages.select_related('user')
            .prefetch_related('attachments')
            .order_by('created_at', 'id')
        )
        for chat_message in messages_for_chat:
            if chat_message.role == 'ASSISTANT' and not chat_message.reply_pending:
                # Always show export after every assistant response (including first reply and text-only instructions)
                # This addresses the request to give export option after **every** assistant response.
                chat_message.show_report_link = True
                # Use the conversation's batch if available, otherwise project-level report
                chat_message.batch_id = (
                    getattr(chat_message, 'batch_id', None)
                    or (selected_conversation.batch.id if selected_conversation and selected_conversation.batch else '')
                )
            else:
                chat_message.show_report_link = False
        chat_uploads = selected_conversation.uploads.order_by('-uploaded_at')
        unattached_uploads = chat_uploads.filter(chat_message__isnull=True)
        is_processing = (
            chat_uploads.filter(status__in=['PENDING', 'PROCESSING']).exists()
            or selected_conversation.messages.filter(reply_pending=True).exists()
        )

    return render(request, 'analyzer/chat_workspace.html', {
        'projects': projects,
        'default_chat_project_id': (
            selected_conversation.project_id if selected_conversation
            else (
                requested_project.id if requested_project
                else (projects[0].id if projects else None)
            )
        ),
        'conversations': conversations,
        'selected_conversation': selected_conversation,
        'messages_for_chat': messages_for_chat,
        'chat_uploads': chat_uploads,
        'unattached_uploads': unattached_uploads,
        'is_processing': is_processing,
    })


@login_required(login_url='login')
def chat_conversation_status_api(request, conversation_id):
    conversation = get_object_or_404(
        ChatConversation, id=conversation_id, user=request.user, project__user=request.user
    )
    return JsonResponse({
        'is_processing': (
            conversation.uploads.filter(status__in=['PENDING', 'PROCESSING']).exists()
            or conversation.messages.filter(reply_pending=True).exists()
        ),
    })


@login_required(login_url='login')
def project_list_view(request):
    from django.db.models import Prefetch
    projects = Project.objects.filter(user=request.user).order_by('-created_at').prefetch_related(
        Prefetch('bank_accounts', queryset=BankAccount.objects.filter(is_manual=True))
    )
    
    if request.method == 'POST':
        form = ProjectForm(request.POST)
        if form.is_valid():
            project = form.save(commit=False)
            project.user = request.user
            project.save()
            messages.success(request, f"Project '{project.name}' created successfully.")
            return redirect('project_setup', project_id=project.id)
    else:
        form = ProjectForm()

    total_accounts = sum(len(p.bank_accounts.all()) for p in projects)
    no_account_projects = sum(1 for p in projects if len(p.bank_accounts.all()) == 0)

    return render(request, 'analyzer/project_list.html', {
        'projects': projects,
        'form': form,
        'total_accounts': total_accounts,
        'no_account_projects': no_account_projects,
    })


@login_required(login_url='login')
def project_workspace_view(request):
    from django.db.models import Prefetch
    projects = Project.objects.filter(user=request.user).order_by('-created_at').prefetch_related(
        Prefetch('bank_accounts', queryset=BankAccount.objects.filter(is_manual=True))
    )

    if request.method == 'POST':
        form = ProjectForm(request.POST)
        if form.is_valid():
            project = form.save(commit=False)
            project.user = request.user
            project.save()
            messages.success(request, f"Project '{project.name}' created successfully.")
            return redirect('project_setup', project_id=project.id)
    else:
        form = ProjectForm()

    return render(request, 'analyzer/project_workspace.html', {
        'projects': projects,
        'form': form,
    })

@login_required(login_url='login')
def project_setup_view(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    account_form = BankAccountForm()
    
    if request.method == 'POST':
        if 'add_account' in request.POST:
            account_count, error = _create_manual_bank_accounts(project, request.POST)
            if error:
                messages.error(request, error)
            else:
                label = 'account' if account_count == 1 else 'accounts'
                messages.success(request, f"Added {account_count} bank {label}.")
            return redirect('project_setup', project_id=project.id)
        elif 'finish_setup' in request.POST:
            if BankAccount.objects.filter(project=project, is_manual=True).exists():
                return redirect('project_detail', project_id=project.id)
            else:
                messages.error(request, "You must add at least one bank account to continue to the analyzer.")
    accounts = BankAccount.objects.filter(project=project, is_manual=True).order_by('bank_name')
    
    return render(request, 'analyzer/project_setup.html', {
        'project': project,
        'account_form': account_form,
        'accounts': accounts
    })

@login_required(login_url='login')
def project_detail_view(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)

    if request.method == 'POST':
        if 'update_project' in request.POST:
            form = ProjectForm(request.POST, instance=project)
            if form.is_valid():
                form.save()
                messages.success(request, f"Project '{project.name}' updated successfully.")
            else:
                messages.error(request, "Error updating project.")
            return redirect('project_detail', project_id=project.id)
        elif 'add_account' in request.POST:
            account_count, error = _create_manual_bank_accounts(project, request.POST)
            if error:
                messages.error(request, error)
            else:
                label = 'account' if account_count == 1 else 'accounts'
                messages.success(request, f"Added {account_count} bank {label}.")
            return redirect('project_detail', project_id=project.id)
        elif 'review_chat_submit' in request.POST:
            from .models import AnalysisBatch

            instruction = request.POST.get('message', '').strip()
            files = request.FILES.getlist('file')
            chat_form = StatementUploadForm(request.POST, request.FILES)
            raw_manifest = request.POST.get('chunk_manifest', '').strip()
            batch_id = request.POST.get('batch_id') or request.GET.get('batch_id')
            batch = (
                get_object_or_404(AnalysisBatch, id=batch_id, project=project)
                if batch_id else AnalysisBatch.objects.filter(project=project).order_by('-created_at').first()
            )

            if not instruction:
                messages.error(request, "Add a message or correction before submitting.")
            elif files or raw_manifest:
                staged_files = []
                upload_id = None
                source_type = request.POST.get('source_type', 'STATEMENT')
                if source_type not in dict(StatementUpload.SOURCE_CHOICES):
                    messages.error(request, "Choose a valid file type.")
                elif raw_manifest:
                    try:
                        upload_id, manifest_files = _parse_chat_upload_manifest(
                            raw_manifest, request.user.id, project.id
                        )
                        staging_directory = _chat_upload_directory(request.user.id, project.id, upload_id)
                        staged_files = _assemble_chat_uploads(staging_directory, manifest_files)
                    except ValueError as error:
                        messages.error(request, str(error))
                elif chat_form.is_valid():
                    source_type = chat_form.cleaned_data.get('source_type', 'STATEMENT')
                else:
                    messages.error(request, f"Upload form is invalid: {chat_form.errors}")

                if (files and chat_form.is_valid()) or staged_files:
                    if not batch:
                        batch = AnalysisBatch.objects.create(project=project, name="Batch 1")
                    upload_ids = []
                    if staged_files:
                        for path, filename in staged_files:
                            with path.open('rb') as uploaded_file:
                                upload = StatementUpload.objects.create(
                                    file=File(uploaded_file, name=filename),
                                    project=project,
                                    batch=batch,
                                    user=request.user,
                                    status='PENDING',
                                    source_type=source_type,
                                    processing_instructions=instruction,
                                )
                            upload_ids.append(upload.id)
                    else:
                        for file in files:
                            upload = StatementUpload.objects.create(
                                file=file,
                                project=project,
                                batch=batch,
                                user=request.user,
                                status='PENDING',
                                source_type=source_type,
                                processing_instructions=instruction,
                            )
                            upload_ids.append(upload.id)
                    if upload_id:
                        shutil.rmtree(_chat_upload_directory(request.user.id, project.id, upload_id))
                    ProjectChatMessage.objects.create(
                        project=project, batch=batch, user=request.user,
                        role='REVIEWER', content=instruction,
                    )
                    ProjectChatMessage.objects.create(
                        project=project, batch=batch, user=request.user,
                        role='ASSISTANT',
                        content=f"Queued {len(upload_ids)} file(s) for analysis using your instructions.",
                    )
                    threading.Thread(
                        target=process_batch_in_background,
                        args=(upload_ids, project.id, batch.id)
                    ).start()
                    messages.success(request, f"Started processing {len(upload_ids)} file(s) for {batch.name}.")
            elif batch:
                target_uploads = list(StatementUpload.objects.filter(project=project, batch=batch))
                if not target_uploads:
                    messages.error(request, "Attach files first; there are no documents in this batch to reprocess.")
                elif any(upload.status in ('PENDING', 'PROCESSING') for upload in target_uploads):
                    messages.error(request, "Wait for the current batch processing to finish before reprocessing it.")
                else:
                    ProjectChatMessage.objects.create(
                        project=project, batch=batch, user=request.user,
                        role='REVIEWER', content=instruction,
                    )
                    for upload in target_uploads:
                        upload.processing_instructions = '\n\n'.join(
                            part for part in (upload.processing_instructions, instruction) if part
                        )
                        upload.status = 'PENDING'
                        upload.error_message = None
                        upload.save(update_fields=['processing_instructions', 'status', 'error_message'])
                        upload.bank_accounts.all().delete()
                    ProjectChatMessage.objects.create(
                        project=project, batch=batch, user=request.user,
                        role='ASSISTANT',
                        content=f"Reprocessing {len(target_uploads)} document(s) in {batch.name} with your updated instructions.",
                    )
                    threading.Thread(
                        target=process_batch_in_background,
                        args=([upload.id for upload in target_uploads], project.id, batch.id)
                    ).start()
                    messages.success(request, f"Reprocessing {len(target_uploads)} document(s) in {batch.name}.")
            else:
                messages.error(request, "Attach a statement or reconciliation file to start a batch.")

            from django.urls import reverse
            url = reverse('project_detail', kwargs={'project_id': project.id})
            return redirect(f"{url}?batch_id={batch.id}#review" if batch else f"{url}#review")
        elif 'upload_action' in request.POST or 'upload_statements' in request.POST:
            from .models import AnalysisBatch
            upload_form = StatementUploadForm(request.POST, request.FILES)
            if upload_form.is_valid():
                files = request.FILES.getlist('file')
                source_type = upload_form.cleaned_data.get('source_type', 'STATEMENT')
                upload_action = request.POST.get('upload_action', 'current_batch')
                
                if upload_action == 'new_batch':
                    batch_count = AnalysisBatch.objects.filter(project=project).count()
                    batch = AnalysisBatch.objects.create(project=project, name=f"Batch {batch_count + 1}")
                else:
                    batch_id = request.POST.get('batch_id') or request.GET.get('batch_id')
                    if batch_id:
                        batch = get_object_or_404(AnalysisBatch, id=batch_id, project=project)
                    else:
                        batch = AnalysisBatch.objects.filter(project=project).order_by('-created_at').first()
                        if not batch:
                            batch = AnalysisBatch.objects.create(project=project, name="Batch 1")

                if files:
                    upload_ids = []
                    for f in files:
                        upload = StatementUpload.objects.create(file=f, project=project, batch=batch, user=request.user, status='PENDING', source_type=source_type)
                        upload_ids.append(upload.id)
                    
                    if upload_ids:
                        threading.Thread(
                            target=process_batch_in_background,
                            args=(upload_ids, project.id, batch.id)
                        ).start()
                        messages.success(request, f"Started processing {len(upload_ids)} statement(s) for {batch.name}.")
                from django.urls import reverse
                url = reverse('project_detail', kwargs={'project_id': project.id})
                return redirect(f"{url}?batch_id={batch.id}#documents")
            else:
                messages.error(request, f"Form is invalid: {upload_form.errors}")
    
    account_form = BankAccountForm()
    upload_form = StatementUploadForm(initial={'project': project})
    upload_form.fields['project'].widget = upload_form.fields['project'].hidden_widget()

    from .models import AnalysisBatch
    batches = AnalysisBatch.objects.filter(project=project).order_by('-created_at')
    
    batch_id = request.GET.get('batch_id')
    if batch_id:
        active_batch = get_object_or_404(AnalysisBatch, id=batch_id, project=project)
    else:
        active_batch = batches.first()

    manual_accounts = BankAccount.objects.filter(project=project, is_manual=True).order_by('bank_name')
    if active_batch:
        uploads = StatementUpload.objects.filter(batch=active_batch).order_by('-uploaded_at')
        raw_accounts = BankAccount.objects.filter(batch=active_batch, upload__isnull=False).order_by('bank_name')
        all_transactions = Transaction.objects.filter(account__batch=active_batch).order_by('-date', '-id')
    else:
        uploads = StatementUpload.objects.none()
        raw_accounts = BankAccount.objects.none()
        raw_accounts = BankAccount.objects.none()
        all_transactions = Transaction.objects.none()

    interbank_transactions = all_transactions.filter(is_interbank=True)
    regular_transactions = all_transactions.filter(is_interbank=False)

    aggregated_accounts = {}
    for acc in raw_accounts:
        key = (acc.bank_name, acc.account_number)
        if key not in aggregated_accounts:
            aggregated_accounts[key] = {
                'bank_name': acc.bank_name,
                'account_number': acc.account_number,
                'account_holder': acc.account_holder,
                'start_date': acc.start_date,
                'end_date': acc.end_date,
                'total_deposits': Decimal('0.00'),
                'total_payments': Decimal('0.00'),
                'total_interbank_deposits': Decimal('0.00'),
                'total_interbank_payments': Decimal('0.00'),
                'net_deposits': Decimal('0.00'),
                'net_payments': Decimal('0.00'),
            }
        grp = aggregated_accounts[key]
        grp['total_deposits'] += acc.total_deposits
        grp['total_payments'] += acc.total_payments
        grp['total_interbank_deposits'] += acc.total_interbank_deposits
        grp['total_interbank_payments'] += acc.total_interbank_payments
        grp['net_deposits'] += acc.net_deposits
        grp['net_payments'] += acc.net_payments
        if acc.start_date and (not grp['start_date'] or acc.start_date < grp['start_date']):
            grp['start_date'] = acc.start_date
        if acc.end_date and (not grp['end_date'] or acc.end_date > grp['end_date']):
            grp['end_date'] = acc.end_date

    accounts = sorted(aggregated_accounts.values(), key=lambda x: x['bank_name'])

    global_total_deposits = raw_accounts.aggregate(total=Sum('total_deposits'))['total'] or Decimal('0.00')
    global_total_payments = raw_accounts.aggregate(total=Sum('total_payments'))['total'] or Decimal('0.00')
    global_total_interbank_deposits = raw_accounts.aggregate(total=Sum('total_interbank_deposits'))['total'] or Decimal('0.00')
    global_total_interbank_payments = raw_accounts.aggregate(total=Sum('total_interbank_payments'))['total'] or Decimal('0.00')
    global_net_deposits = raw_accounts.aggregate(total=Sum('net_deposits'))['total'] or Decimal('0.00')
    global_net_payments = raw_accounts.aggregate(total=Sum('net_payments'))['total'] or Decimal('0.00')
    global_net_cash_flow = global_net_deposits - global_net_payments

    # Monthly cash flow for chart
    import json as _json
    from django.db.models.functions import TruncMonth
    from django.db.models import Q as DQ
    monthly_qs = regular_transactions.annotate(
        month=TruncMonth('date')
    ).values('month').annotate(
        inflow=Sum('amount', filter=DQ(amount__gt=0)),
        outflow=Sum('amount', filter=DQ(amount__lt=0))
    ).order_by('month')

    monthly_labels = []
    monthly_inflow = []
    monthly_outflow = []
    for row in monthly_qs:
        if row['month']:
            monthly_labels.append(row['month'].strftime('%b %Y'))
            monthly_inflow.append(float(row['inflow'] or 0))
            monthly_outflow.append(float(abs(row['outflow'] or 0)))

    interbank_count = interbank_transactions.count()
    failed_uploads = uploads.filter(status='FAILED')
    exceptions_count = failed_uploads.count()
    chat_messages = list(
        ProjectChatMessage.objects.filter(project=project, batch=active_batch)
        .select_related('user').order_by('-created_at', '-id')[:50]
    )
    chat_messages.reverse()

    context = {
        'project': project,
        'account_form': account_form,
        'upload_form': upload_form,
        'uploads': uploads,
        'manual_accounts': manual_accounts,
        'accounts': accounts,
        'all_transactions': all_transactions[:500],
        'interbank_transactions': interbank_transactions[:300],
        'failed_uploads': failed_uploads,
        'global_total_deposits': global_total_deposits,
        'global_total_payments': global_total_payments,
        'global_total_interbank_deposits': global_total_interbank_deposits,
        'global_total_interbank_payments': global_total_interbank_payments,
        'global_net_deposits': global_net_deposits,
        'global_net_payments': global_net_payments,
        'global_net_cash_flow': global_net_cash_flow,
        'monthly_labels': _json.dumps(monthly_labels),
        'monthly_inflow': _json.dumps(monthly_inflow),
        'monthly_outflow': _json.dumps(monthly_outflow),
        'interbank_count': interbank_count,
        'exceptions_count': exceptions_count,
        'uploads_count': uploads.count(),
        'batches': batches,
        'active_batch': active_batch,
        'chat_messages': chat_messages,
    }
    return render(request, 'analyzer/project_detail.html', context)



@login_required(login_url='login')
def delete_project_view(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    
    if request.method == 'POST':
        project_name = project.name
        project.delete()
        messages.success(request, f"Project '{project_name}' deleted successfully.")
        
    referer = request.META.get('HTTP_REFERER')
    if referer:
        return redirect(referer)
    return redirect('project_list')


@login_required(login_url='login')
def delete_upload_view(request, project_id, upload_id):
    try:
        project = get_object_or_404(Project, id=project_id, user=request.user)
        upload = StatementUpload.objects.get(id=upload_id, project=project)
        filename = upload.filename()

        if upload.file:
            try:
                if os.path.exists(upload.file.path):
                    os.remove(upload.file.path)
            except Exception:
                pass

        upload.delete()

        detect_interbank_transactions(project_id=project.id)
        messages.success(request, f"Deleted statement {filename} and recalculated accounts.")
    except StatementUpload.DoesNotExist:
        messages.error(request, "Statement not found.")

    from django.urls import reverse
    url = reverse('project_detail', kwargs={'project_id': project_id})
    return redirect(f"{url}#documents")

@login_required(login_url='login')
def bulk_delete_uploads_view(request, project_id):
    if request.method == 'POST':
        project = get_object_or_404(Project, id=project_id, user=request.user)
        upload_ids = request.POST.getlist('upload_ids')
        if not upload_ids:
            messages.warning(request, "No documents selected for deletion.")
        else:
            uploads = StatementUpload.objects.filter(id__in=upload_ids, project=project)
            deleted_count = 0
            for upload in uploads:
                if upload.file:
                    try:
                        if os.path.exists(upload.file.path):
                            os.remove(upload.file.path)
                    except Exception:
                        pass
                upload.delete()
                deleted_count += 1
            if deleted_count > 0:
                detect_interbank_transactions(project_id=project.id)
                messages.success(request, f"Deleted {deleted_count} document(s) and recalculated accounts.")
    
    from django.urls import reverse
    url = reverse('project_detail', kwargs={'project_id': project_id})
    return redirect(f"{url}#documents")

@login_required(login_url='login')
def delete_account_view(request, project_id, account_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    account = get_object_or_404(BankAccount, id=account_id, project=project)
    
    if request.method == 'POST':
        account.delete()
        detect_interbank_transactions(project_id=project.id)
        messages.success(request, "Bank account deleted successfully.")
        
    return redirect('project_setup', project_id=project_id)

@login_required(login_url='login')
def edit_account_view(request, project_id, account_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    account = get_object_or_404(BankAccount, id=account_id, project=project)
    
    if request.method == 'POST':
        form = BankAccountForm(request.POST, instance=account)
        if form.is_valid():
            form.save()
            detect_interbank_transactions(project_id=project.id)
            messages.success(request, "Bank account updated successfully.")
        else:
            messages.error(request, "Error updating bank account.")
            
    return redirect('project_setup', project_id=project_id)


@login_required(login_url='login')
def download_report_view(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    
    batch_id = request.GET.get('batch_id')
    
    manual_accounts = BankAccount.objects.filter(project=project, is_manual=True).order_by('bank_name')

    if batch_id:
        accounts = BankAccount.objects.filter(project=project, batch_id=batch_id, upload__isnull=False).order_by('bank_name')
    else:
        accounts = BankAccount.objects.filter(project=project, upload__isnull=False).order_by('bank_name')

    if not accounts.exists() and not manual_accounts.exists():
        messages.warning(request, "No bank statements or manual accounts available to generate report.")
        from django.urls import reverse
        url = reverse('project_detail', kwargs={'project_id': project_id})
        return redirect(f"{url}?batch_id={batch_id}" if batch_id else url)

    with tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx') as tmp:
        tmp_path = tmp.name

    try:
        generate_excel_report(accounts, tmp_path, manual_accounts=manual_accounts)
        with open(tmp_path, 'rb') as f:
            file_data = f.read()

        response = HttpResponse(
            file_data,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename="{project.name}_Cashflow_Report.xlsx"'
        return response
    except Exception as e:
        messages.error(request, f"Error generating Excel report: {str(e)}")
        return redirect('project_detail', project_id=project_id)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


@login_required(login_url='login')
def upload_status_api(request, project_id):
    project = get_object_or_404(Project, id=project_id, user=request.user)
    is_processing = StatementUpload.objects.filter(
        project=project,
        status__in=['PENDING', 'PROCESSING']
    ).exists()
    return JsonResponse({'is_processing': is_processing})

@login_required(login_url='login')
def global_upload_status_api(request):
    processing_uploads = StatementUpload.objects.filter(
        user=request.user,
        status__in=['PENDING', 'PROCESSING']
    )
    is_processing = processing_uploads.exists()
    has_reconciliation = processing_uploads.filter(source_type='RECONCILIATION').exists()
    
    return JsonResponse({
        'is_processing': is_processing,
        'has_reconciliation': has_reconciliation
    })

@login_required(login_url='login')
def bank_account_list_view(request):
    projects = Project.objects.filter(user=request.user)
    
    if request.method == 'POST':
        if 'add_account' in request.POST:
            project_id = request.POST.get('project_id')
            if not project_id:
                messages.error(request, "You must select a project.")
                return redirect('bank_account_list')
                
            project = get_object_or_404(Project, id=project_id, user=request.user)
            form = BankAccountForm(request.POST)
            if form.is_valid():
                account = form.save(commit=False)
                account.project = project
                account.is_manual = True
                account.save()
                messages.success(request, "Bank account added successfully.")
            else:
                messages.error(request, "Error adding bank account.")
            return redirect('bank_account_list')
            
        elif 'edit_account' in request.POST:
            account_id = request.POST.get('account_id')
            account = get_object_or_404(BankAccount, id=account_id, project__user=request.user)
            form = BankAccountForm(request.POST, instance=account)
            if form.is_valid():
                updated_account = form.save(commit=False)
                new_project_id = request.POST.get('project_id')
                if new_project_id:
                    new_project = get_object_or_404(Project, id=new_project_id, user=request.user)
                    updated_account.project = new_project
                updated_account.save()
                messages.success(request, "Bank account updated successfully.")
            else:
                messages.error(request, "Error updating bank account.")
            return redirect('bank_account_list')
            
        elif 'delete_account' in request.POST:
            account_id = request.POST.get('account_id')
            account = get_object_or_404(BankAccount, id=account_id, project__user=request.user)
            account.delete()
            messages.success(request, "Bank account deleted successfully.")
            return redirect('bank_account_list')

    accounts = BankAccount.objects.filter(project__user=request.user, is_manual=True).select_related('project').order_by('bank_name')
    
    return render(request, 'analyzer/bank_account_list.html', {
        'accounts': accounts,
        'projects': projects,
    })

