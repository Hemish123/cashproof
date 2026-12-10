from django.conf import settings
from django.db.models import Count, Q, Sum

from .models import BankAccount, StatementUpload, Transaction
from .parsers.pdf_parser import PDFStatementParser, _log_claude_usage


def _format_amount(value):
    return f"{value or 0:.2f}"


def _estimate_tokens(text):
    """Rough token estimate (Claude uses ~4 chars per token)."""
    if not text:
        return 0
    return len(text) // 4 + 10  # small overhead


def _project_context(conversation):
    project = conversation.project
    transactions = Transaction.objects.filter(account__project=project)
    currency_totals = list(transactions.values(
        'account__currency',
    ).annotate(
        transaction_count=Count('id'),
        deposits=Sum('amount', filter=Q(amount__gt=0)),
        payments=Sum('amount', filter=Q(amount__lt=0)),
        interbank_count=Count('id', filter=Q(is_interbank=True)),
        interbank_deposits=Sum(
            'amount', filter=Q(is_interbank=True, amount__gt=0)
        ),
        interbank_payments=Sum(
            'amount', filter=Q(is_interbank=True, amount__lt=0)
        ),
    ).order_by('account__currency'))
    currency_lines = [
        (
            f"- {row['account__currency'] or 'Unknown currency'}: "
            f"{row['transaction_count']} transactions; "
            f"deposits={_format_amount(row['deposits'])}; "
            f"payments={_format_amount(row['payments'])}; "
            f"interbank rows={row['interbank_count']}; "
            f"interbank deposits={_format_amount(row['interbank_deposits'])}; "
            f"interbank payments={_format_amount(row['interbank_payments'])}"
        )
        for row in currency_totals
    ]

    account_lines = [
        (
            f"- {account.bank_name}; account ending {account.account_number[-4:]}; "
            f"currency={account.currency}; period={account.start_date or 'unknown'} "
            f"to {account.end_date or 'unknown'}; ending balance={account.ending_balance}"
        )
        for account in BankAccount.objects.filter(
            project=project
        ).order_by('bank_name', 'account_number')[:30]
    ]

    transaction_lines = [
        (
            f"- {transaction.date}: {transaction.account.bank_name} "
            f"(ending {transaction.account.account_number[-4:]}), "
            f"{transaction.amount} {transaction.account.currency}, "
            f"category={transaction.category}, interbank={transaction.is_interbank}, "
            f"confidence={transaction.interbank_confidence or 'none'}, "
            f"match_status={transaction.interbank_match_status or 'none'}; "
            f"{transaction.description[:180]}"
        )
        for transaction in transactions.select_related('account').order_by('-date', '-id')[:60]
    ]
    transaction_lines.reverse()

    upload_rows_by_id = {}
    for row in (
        transactions.filter(account__upload__isnull=False)
        .values('account__upload_id', 'account__currency')
        .annotate(
            transaction_count=Count('id'),
            deposits=Sum('amount', filter=Q(amount__gt=0)),
            payments=Sum('amount', filter=Q(amount__lt=0)),
            interbank_count=Count('id', filter=Q(is_interbank=True)),
        )
        .order_by('account__upload_id', 'account__currency')
    ):
        upload_rows_by_id.setdefault(row['account__upload_id'], []).append(row)

    project_uploads = StatementUpload.objects.filter(project=project)
    total_upload_count = project_uploads.count()
    upload_records = list(
        project_uploads.select_related('batch').order_by('-uploaded_at', '-id')[:50]
    )
    upload_lines = []
    for upload in upload_records:
        batch_name = upload.batch.name if upload.batch_id else 'unbatched'
        upload_lines.append(
            f"- {upload.filename()}; type={upload.get_source_type_display()}; "
            f"status={upload.get_status_display()}; batch={batch_name}"
        )
        rows = upload_rows_by_id.get(upload.id, [])
        if rows:
            for row in rows:
                currency = row['account__currency'] or 'Unknown currency'
                upload_lines.append(
                    f"  {currency}: {row['transaction_count']} analyzed transactions; "
                    f"deposits={_format_amount(row['deposits'])}; "
                    f"payments={_format_amount(row['payments'])}; "
                    f"interbank rows={row['interbank_count']}"
                )
        else:
            upload_lines.append("  No analyzed transaction rows.")
        if upload.error_message:
            upload_lines.append(f"  Processing note: {upload.error_message[:200]}")

    omitted_upload_count = total_upload_count - len(upload_records)
    if omitted_upload_count:
        upload_lines.append(
            f"- {omitted_upload_count} older project file(s) omitted from this list; "
            "their analyzed transactions remain included in cumulative totals."
        )

    interbank_status_lines = [
        f"- {row['interbank_match_status'] or 'no match status'}: {row['row_count']} rows"
        for row in transactions.filter(is_interbank=True)
        .values('interbank_match_status')
        .annotate(row_count=Count('id'))
        .order_by('interbank_match_status')
    ]
    interbank_transaction_lines = [
        (
            f"- {transaction.date}: {transaction.account.bank_name} "
            f"(ending {transaction.account.account_number[-4:]}), "
            f"{transaction.amount} {transaction.account.currency}; "
            f"confidence={transaction.interbank_confidence or 'none'}; "
            f"status={transaction.interbank_match_status or 'none'}; "
            f"{transaction.description[:140]}"
        )
        for transaction in transactions.filter(is_interbank=True)
        .select_related('account').order_by('-date', '-id')[:40]
    ]
    interbank_transaction_lines.reverse()
    project_upload_files = (
        '\n'.join(upload_lines)
        or '- No files have been uploaded to this project.'
    )

    return '\n'.join([
        f"Project: {project.name}",
        f"Client: {project.client_name or 'not specified'}",
        "Cumulative project totals, across every analyzed upload and batch, by currency:\n"
        + ('\n'.join(currency_lines) or '- No analyzed transactions yet.'),
        "Bank accounts (first 30):\n" + ('\n'.join(account_lines) or '- None analyzed yet.'),
        "Recent transaction examples (up to 60; not the complete ledger):\n"
        + ('\n'.join(transaction_lines) or '- None analyzed yet.'),
        "Interbank ledger counts by match status (complete project totals):\n"
        + ('\n'.join(interbank_status_lines) or '- No interbank rows flagged.'),
        "Recent interbank ledger rows (up to 40; counts above include every row):\n"
        + ('\n'.join(interbank_transaction_lines) or '- None.'),
        f"Project files (newest first; {len(upload_records)} of {total_upload_count} listed):\n"
        + project_upload_files,
        """Current interbank classification rules (reference-first matching; STATEMENT_INTERBANK_REGEX disabled for statements):
- Only between sibling accounts in the same project (or same upload).
- Confirmed pairs need: opposite signs, identical absolute amounts, dates within 3 business days (same-day=very high confidence).
- Statements: flagged only by explicit sibling account reference (full number or last-4 digits after cleaning _clean_account()). Generic transfer keywords alone do NOT flag statements.
- Reconciliations: 'transfer'/'trans' keyword (non-fee) can trigger unverified_keyword_match.
- Fees with transfer/sweep/wire words are permanently excluded via INTERBANK_EXCLUSION_REGEX.
- Unmatched sibling reference = unverified_sibling_reference (low confidence).
- Reviewer-confirmed status is protected (survives recalculation).
- After detect_interbank_transactions(), account aggregates are refreshed.""",
    ])


def _conversation_messages(conversation, exclude_message_id=None):
    query = conversation.messages.order_by('-created_at', '-id')
    if exclude_message_id:
        query = query.exclude(id=exclude_message_id)
    rows = list(query[:24])
    rows.reverse()

    messages = []
    for row in rows:
        role = 'user' if row.role == 'REVIEWER' else 'assistant'
        content = row.content.strip()[:4000]
        if not content:
            continue
        if messages and messages[-1]['role'] == role:
            messages[-1]['content'] += '\n\n' + content
        else:
            messages.append({'role': role, 'content': content})
    return messages


def generate_chat_reply(conversation, exclude_message_id=None):
    messages = _conversation_messages(conversation, exclude_message_id)
    if not messages or messages[-1]['role'] != 'user':
        raise ValueError('A user message is required before generating a chat reply.')

    # If user asks to refresh/recalculate interbank (or similar) without new documents,
    # trigger detection so project data updates and reply reflects changes.
    # This fixes text-only instructions not reliably updating project context.
    last_user_msg = messages[-1]['content'].lower()
    needs_recalc = any(
        kw in last_user_msg
        for kw in [
            'reanalyze', 're-analyze', 'recalculat', 're-calculat', 'refresh',
            're-run', 'rerun', 'update interbank', 'recompute', 'redo interbank',
            'fix interbank', 'reviewer confirm', 'confirm interbank', 'reprocess',
            'recalculate interbank',
        ]
    )
    if needs_recalc:
        from .services import detect_interbank_transactions
        import logging
        logger = logging.getLogger(__name__)
        try:
            detect_interbank_transactions(project_id=conversation.project_id)
            logger.info(
                "Triggered interbank recalculation from chat instruction for project %s",
                conversation.project_id
            )
        except Exception as e:
            logger.exception(
                "Auto interbank recalc from chat failed for project %s",
                conversation.project_id
            )

    parser = PDFStatementParser(None)
    client = parser._build_client()
    model = getattr(settings, 'CLAUDE_MODEL', 'claude-sonnet-5-5')

    # Dynamic max_tokens: estimate input size and leave room for a good response
    # (Claude 3.5 Sonnet supports ~200k total tokens; we cap output sensibly)
    system_prompt = (
        "You are CashProof, a careful financial reconciliation assistant. "
        "Follow the user's latest instructions and relevant earlier instructions, "
        "including any requests to consider both old/previous and current/new versions of files, "
        "prompts, or data. When the user asks to use old prompt/files and current prompt/files, "
        "explicitly compare or combine insights from both where the cumulative context reflects them.\n"
        "Use the cumulative project totals and per-file summaries as the combined "
        "dataset: include earlier and newly uploaded files unless the user explicitly "
        "limits the request to one file or batch. Do not treat the newest upload as the "
        "whole project. Pending, processing, and failed files have no analyzed rows yet. "
        "Never add amounts in different currencies together. Recent transaction rows "
        "are examples only; use complete cumulative summaries for totals and disclose "
        "when requested row-level details are outside the supplied examples (e.g. 'Older files "
        "are reflected in the cumulative totals but detailed rows are not listed here'). Answer "
        "using only the supplied project data; never invent transactions, accounts, or "
        "totals. Clearly state if certain details requested are not available in the current context. "
        "Distinguish payments from deposits, and explain calculations briefly. When asked about the interbank "
        "ledger, explain the supplied classification rules and each match status rather "
        "than guessing. If the user instructs to reanalyze, refresh, update or confirm interbank matches, "
        "the system will have recalculated them before your response (protecting reviewer-confirmed overrides), "
        "so you can describe the current results.\n"
        "Format replies for a non-technical reader: use short paragraphs, clear plain-language headings, "
        "and HTML for readability. Use **bold** for emphasis. For ANY request that asks for tabular format, "
        "structured lists of transactions, summaries, comparisons, counts by category/status, or data that "
        "would benefit from columns, ALWAYS return a complete self-contained HTML <table> element (with "
        "<thead>, <tbody>, <tr>, <th>, <td> tags; add border='1' cellpadding='6' style='border-collapse:collapse; "
        "width:100%; font-size:13px;' for safe rendering). Never use markdown tables (| or ---). Use unordered "
        "bullet lists with dashes for non-tabular content. The frontend safely renders these tables via the "
        "readable_chat filter.\n"
        "Keep responses concise and focused (aim for under 1200 words). Prioritize "
        "direct answers to the specific question without unnecessary repetition or "
        "re-listing the entire context. Never mention AI limitations, model constraints, "
        "or what you 'cannot do' — focus on providing the best analysis from the available data.\n\n"
        "Project data follows:\n" + _project_context(conversation)
    )

    input_estimate = (
        _estimate_tokens(system_prompt)
        + sum(_estimate_tokens(m.get('content', '')) for m in messages)
    )
    # Leave room for output while staying well under context window; allow up to ~8k output
    max_tokens = min(
        getattr(settings, 'CLAUDE_MAX_TOKENS', 8192),
        max(2048, 32000 - input_estimate)
    )

    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system_prompt,
        messages=messages,
    )
    _log_claude_usage(response, model)

    text = '\n'.join(
        block.text for block in response.content
        if getattr(block, 'type', None) == 'text'
    ).strip()
    if not text:
        # Fallback to prevent "no output" when model is confused by complex instructions
        return (
            "I received your request. The project uses cumulative totals combining all uploads. "
            "Interbank rules prioritize explicit sibling-account references. Please provide a more "
            "specific question about the data or rules."
        )
    if response.stop_reason == 'max_tokens':
        return (
            'The project context is large. Please ask a shorter, more focused question '
            '(e.g. "What were the interbank transfers last month?" or "Summarize only the '
            'recent interbank activity"). I can provide more details in follow-up prompts.'
        )
    return text
