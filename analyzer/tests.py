import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'statement_analyzer.settings')
import django
django.setup()

from django.test import TestCase, override_settings
from decimal import Decimal
import datetime
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from types import SimpleNamespace
from unittest.mock import Mock

from django.contrib.auth.models import User
from .models import (
    AnalysisBatch, BankAccount, ChatConversation, Project, ProjectChatMessage,
    StatementUpload, Transaction,
)
from .parsers.base import BaseParser
from .services import detect_interbank_transactions

class ClaudeProviderTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from .parsers.pdf_parser import PDFStatementParser
        cls.PDFStatementParser = PDFStatementParser

    def test_build_client_includes_workspace_header_when_configured(self):
        from unittest.mock import patch

        with override_settings(
            CLAUDE_API_KEY='test-api-key',
            CLAUDE_WORKSPACE_ID='test-workspace-id',
        ), patch('analyzer.parsers.pdf_parser.Anthropic') as anthropic:
            self.PDFStatementParser(None)._build_client()

        anthropic.assert_called_once_with(
            api_key='test-api-key',
            timeout=90,
            default_headers={'anthropic-workspace-id': 'test-workspace-id'},
        )

    def test_build_client_omits_workspace_header_when_not_configured(self):
        from unittest.mock import patch

        with override_settings(CLAUDE_API_KEY='test-api-key', CLAUDE_WORKSPACE_ID=None), \
                patch('analyzer.parsers.pdf_parser.Anthropic') as anthropic:
            self.PDFStatementParser(None)._build_client()

        anthropic.assert_called_once_with(api_key='test-api-key', timeout=90)

    def test_workspace_scope_error_gets_actionable_message_without_rule_fallback(self):
        error = Exception(
            "This API key is not scoped to a workspace, so this request must include "
            "the anthropic-workspace-id header."
        )
        parser = self.PDFStatementParser(None)
        client = Mock()
        client.messages.create.side_effect = error

        with self.assertRaisesRegex(
            ValueError,
            "Set ANTHROPIC_WORKSPACE_ID.*scoped to one workspace",
        ) as raised:
            parser._ai_request(client, [
                {'role': 'system', 'content': 'Return valid JSON only.'},
                {'role': 'user', 'content': 'Test Claude connection.'},
            ], max_retries=1)

        self.assertNotIn('not scoped to a workspace', str(raised.exception))

    def test_parse_does_not_fallback_after_workspace_configuration_error(self):
        from unittest.mock import patch
        from .parsers.pdf_parser import _ClaudeWorkspaceConfigurationError

        parser = self.PDFStatementParser(None)
        with patch.object(
            parser,
            '_parse_via_claude',
            side_effect=_ClaudeWorkspaceConfigurationError('Configure the Claude workspace.'),
        ), patch.object(parser, '_parse_via_legacy_rules') as fallback:
            with self.assertRaisesRegex(ValueError, 'Configure the Claude workspace'):
                parser.parse()

        fallback.assert_not_called()

    def test_reviewer_corrections_are_included_in_transaction_prompt(self):
        parser = self.PDFStatementParser(None)
        parser.review_instructions = 'The May 12 transfer to account 1234 is interbank.'

        instruction = parser._tx_instruction([1])

        self.assertIn(parser.review_instructions, instruction)
        self.assertIn('"reviewer_confirmed_interbank"', instruction)

    def test_request_converts_openai_image_blocks_to_claude_images(self):
        from unittest.mock import patch

        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            stop_reason='end_turn',
            content=[SimpleNamespace(type='text', text='{"ok": true}')],
            usage=SimpleNamespace(input_tokens=12, output_tokens=5),
        )
        parser = PDFStatementParser(None)

        with patch('builtins.print'):
            result = parser._ai_request(client, [
                {'role': 'system', 'content': 'Extract transactions.'},
                {'role': 'user', 'content': [
                    {'type': 'text', 'text': 'Read this page.'},
                    {'type': 'image_url', 'image_url': {
                        'url': 'data:image/jpeg;base64,YWJj', 'detail': 'high',
                    }},
                ]},
            ])

        self.assertEqual(result, {'ok': True})
        kwargs = client.messages.create.call_args.kwargs
        self.assertEqual(kwargs['system'], 'Extract transactions.')
        self.assertEqual(kwargs['messages'][0]['content'][1], {
            'type': 'image',
            'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': 'YWJj'},
        })

    def test_request_logs_token_usage_and_estimated_cost_without_exposing_prompt(self):
        from unittest.mock import patch

        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            stop_reason='end_turn',
            content=[SimpleNamespace(type='text', text='{"ok": true}')],
            usage=SimpleNamespace(input_tokens=1200, output_tokens=300),
        )
        parser = PDFStatementParser(None)

        with patch('builtins.print') as print_log:
            parser._ai_request(
                client,
                [
                    {'role': 'system', 'content': 'private prompt text'},
                    {'role': 'user', 'content': 'private user message'},
                ],
                model='claude-sonnet-5-5',
            )

        print_log.assert_called_once_with(
            '[CLAUDE_USAGE] model=claude-sonnet-5-5 input_tokens=1200 '
            'output_tokens=300 total_tokens=1500 input_cost_usd=0.00240000 '
            'output_cost_usd=0.00300000 estimated_cost_usd=0.00540000'
        )

    def test_request_uses_configured_output_token_limit(self):
        from unittest.mock import patch

        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            stop_reason='end_turn',
            content=[SimpleNamespace(type='text', text='{"ok": true}')],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        )
        parser = PDFStatementParser(None)

        with override_settings(CLAUDE_MAX_TOKENS=32768), patch('builtins.print'):
            parser._ai_request(client, [
                {'role': 'system', 'content': 'Extract.'},
                {'role': 'user', 'content': 'Test.'},
            ])

        self.assertEqual(client.messages.create.call_args.kwargs['max_tokens'], 32768)

    def test_request_estimates_cost_for_configured_haiku_model(self):
        from unittest.mock import patch

        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            stop_reason='end_turn',
            content=[SimpleNamespace(type='text', text='{"ok": true}')],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
        )
        parser = PDFStatementParser(None)

        with patch('builtins.print') as print_log:
            parser._ai_request(
                client,
                [
                    {'role': 'system', 'content': 'Extract.'},
                    {'role': 'user', 'content': 'Test.'},
                ],
                model='claude-haiku-4-5',
            )

        print_log.assert_called_once_with(
            '[CLAUDE_USAGE] model=claude-haiku-4-5 input_tokens=1000 '
            'output_tokens=200 total_tokens=1200 input_cost_usd=0.00100000 '
            'output_cost_usd=0.00100000 estimated_cost_usd=0.00200000'
        )

    def test_request_reports_unconfigured_model_cost_as_unavailable(self):
        from unittest.mock import patch

        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            stop_reason='end_turn',
            content=[SimpleNamespace(type='text', text='{"ok": true}')],
            usage=SimpleNamespace(input_tokens=100, output_tokens=25),
        )
        parser = PDFStatementParser(None)

        with patch('builtins.print') as print_log:
            parser._ai_request(
                client,
                [
                    {'role': 'system', 'content': 'Extract.'},
                    {'role': 'user', 'content': 'Test.'},
                ],
                model='unpriced-model',
            )

        print_log.assert_called_once_with(
            '[CLAUDE_USAGE] model=unpriced-model input_tokens=100 '
            'output_tokens=25 total_tokens=125 estimated_cost_usd=unavailable '
            '(no pricing configured)'
        )

    def test_loads_json_combines_concatenated_page_objects(self):
        response = (
            '{"pages":[{"page":1,"page_type":"transactions","transactions":[]}]}'
            '\n{"pages":[{"page":2,"page_type":"summary","transactions":[]}]}'
        )

        parsed = self.PDFStatementParser._loads_json(response)

        self.assertEqual([page['page'] for page in parsed['pages']], [1, 2])

    def test_loads_json_rejects_trailing_prose_and_duplicate_pages(self):
        with self.assertRaisesRegex(ValueError, 'non-JSON text'):
            self.PDFStatementParser._loads_json('{"pages":[]}\\nDone.')

        duplicate_pages = (
            '{"pages":[{"page":1,"transactions":[]}]}'
            '{"pages":[{"page":1,"transactions":[]}]}'
        )
        with self.assertRaisesRegex(ValueError, 'more than one result for page 1'):
            self.PDFStatementParser._loads_json(duplicate_pages)

    def test_haiku_55_cost_uses_high_context_rate_when_over_100k_tokens(self):
        from unittest.mock import patch

        client = Mock()
        client.messages.create.return_value = SimpleNamespace(
            stop_reason='end_turn',
            content=[SimpleNamespace(type='text', text='{"ok": true}')],
            usage=SimpleNamespace(input_tokens=100001, output_tokens=1000),
        )
        parser = PDFStatementParser(None)

        with patch('builtins.print') as print_log:
            parser._ai_request(
                client,
                [
                    {'role': 'system', 'content': 'Extract.'},
                    {'role': 'user', 'content': 'Test.'},
                ],
                model='claude-haiku-5-5',
            )

        print_log.assert_called_once_with(
            '[CLAUDE_USAGE] model=claude-haiku-5-5 input_tokens=100001 '
            'output_tokens=1000 total_tokens=101001 input_cost_usd=0.05000050 '
            'output_cost_usd=0.00250000 estimated_cost_usd=0.05250050'
        )

    def test_chunk_debug_log_includes_page_type_without_document_text(self):
        from unittest.mock import patch

        parser = PDFStatementParser(None)
        parser.is_reconciliation = False
        parser._check_image_pages = set()
        parser._page_totals = []
        page = {'p_idx': 0, 'p_text': 'statement header', 'use_vision': False}

        with patch.object(
            parser,
            '_ai_request',
            return_value={
                'pages': [{'page': 1, 'page_type': 'summary', 'transactions': []}],
            },
        ), patch('builtins.print') as debug_log:
            result = parser._extract_chunk(Mock(), [page], model='claude-haiku-5-5')

        self.assertEqual(result, {'txs': [], 'suspicious': []})
        combined_log = ' '.join(str(call.args[0]) for call in debug_log.call_args_list)
        self.assertIn("page_types={1: 'summary'}", combined_log)
        self.assertNotIn('statement header', combined_log)

class ParserUtilityTests(TestCase):
    def setUp(self):
        self.parser = BaseParser(None)

    def test_clean_amount(self):
        # Normal positive and negative numbers
        self.assertEqual(self.parser.clean_amount("123.45"), Decimal("123.45"))
        self.assertEqual(self.parser.clean_amount("-123.45"), Decimal("-123.45"))
        
        # Dollar signs and commas
        self.assertEqual(self.parser.clean_amount("$1,234.56"), Decimal("1234.56"))
        self.assertEqual(self.parser.clean_amount("-$1,234.56"), Decimal("-1234.56"))

        # Parenthesized negatives
        self.assertEqual(self.parser.clean_amount("(500.00)"), Decimal("-500.00"))
        self.assertEqual(self.parser.clean_amount("($1,200.50)"), Decimal("-1200.50"))

        # End negatives
        self.assertEqual(self.parser.clean_amount("450.00-"), Decimal("-450.00"))

        # Empty/NaN values
        self.assertEqual(self.parser.clean_amount(""), Decimal("0.00"))
        self.assertEqual(self.parser.clean_amount("-"), Decimal("0.00"))
        self.assertEqual(self.parser.clean_amount("nan"), Decimal("0.00"))

    def test_parse_date(self):
        expected = datetime.date(2026, 8, 11)
        
        # Try different formats
        self.assertEqual(self.parser.parse_date("2026-08-11"), expected)
        self.assertEqual(self.parser.parse_date("08/11/2026"), expected)
        self.assertEqual(self.parser.parse_date("15/08/2026"), datetime.date(2026, 8, 15)) # DD/MM/YYYY fallback
        self.assertEqual(self.parser.parse_date("11-Aug-26"), expected)
        self.assertEqual(self.parser.parse_date("11-Aug-2026"), expected)
        self.assertEqual(self.parser.parse_date("Aug 11, 2026"), expected)
        self.assertEqual(self.parser.parse_date("2026.08.11"), expected)
        self.assertEqual(self.parser.parse_date("08/01", 2025), datetime.date(2025, 8, 1)) # Yearless fallback

    def test_matches_header_type(self):
        date_syn = {'date', 'transaction date'}
        desc_syn = {'description', 'details'}
        debit_syn = {'debit', 'withdrawals'}

        # Exact matches
        self.assertTrue(self.parser.matches_header_type("date", date_syn))
        # Substring matches
        self.assertTrue(self.parser.matches_header_type("Transaction Date", date_syn))
        self.assertTrue(self.parser.matches_header_type("Withdrawals (-)", debit_syn))
        self.assertTrue(self.parser.matches_header_type("date of post", date_syn))
        
        # Negative checks
        self.assertFalse(self.parser.matches_header_type("Transaction Date", desc_syn))
        self.assertFalse(self.parser.matches_header_type("amount column", date_syn))

    def test_borderless_line_regex(self):
        import re
        tx_line_re = re.compile(
            r'\b((?:\d{1,2}[-/.]\d{1,2}(?:[-/.]\d{2,4})?|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-zA-Z]*(?:\s*,\s*\d{2,4})?|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-zA-Z]*\s+\d{1,2}(?:\s*,\s*\d{2,4})?))\b'
            r'[\s,]+(.*?)'
            r'\s+(-?\$?\d[\d,]*\.\d{2}(?:\s*-)?|\(\$?\d[\d,]*\.\d{2}\))',
            re.IGNORECASE
        )
        bal_re = re.compile(r'(-?\$?\d[\d,]*\.\d{2}|\(\$?\d[\d,]*\.\d{2}\))')
        
        # Test line with date, description, amount, balance
        line1 = "12/31/2025 Opening Balance 5000.00 5000.00"
        match1 = tx_line_re.search(line1)
        self.assertIsNotNone(match1)
        groups1 = match1.groups()
        self.assertEqual(groups1[0], "12/31/2025")
        self.assertEqual(groups1[1], "Opening Balance")
        self.assertEqual(groups1[2], "5000.00")
        
        remainder1 = line1[match1.end():]
        bal_match1 = bal_re.search(remainder1)
        self.assertIsNotNone(bal_match1)
        self.assertEqual(bal_match1.group(1), "5000.00")

        # Test line without balance column
        line2 = "   * 08/15 Online Transfer to acct 5678 -500.00  ref: 00921"
        match2 = tx_line_re.search(line2)
        self.assertIsNotNone(match2)
        groups2 = match2.groups()
        self.assertEqual(groups2[0], "08/15")
        self.assertEqual(groups2[1], "Online Transfer to acct 5678")
        self.assertEqual(groups2[2], "-500.00")
        
        remainder2 = line2[match2.end():]
        bal_match2 = bal_re.search(remainder2)
        # reference code '00921' is not matched because it lacks a dot and decimal digits
        self.assertIsNone(bal_match2)

        # Test line with comma in date and separation
        line3 = "Dec 31, 2025,  Interest payment  $0.05"
        match3 = tx_line_re.search(line3)
        self.assertIsNotNone(match3)
        groups3 = match3.groups()
        self.assertEqual(groups3[0], "Dec 31, 2025")
        self.assertEqual(groups3[1], "Interest payment")
        self.assertEqual(groups3[2], "$0.05")

    def test_metadata_regex_rules(self):
        import re
        from decimal import Decimal
        text = """
        Citibank Relationship Summary
        ACCOUNT AS OF DECEMBER 31, 2025
        STREAMLINED CHECKING # 801464408
        Beginning Balance: $44,180.32
        """
        
        candidates = []
        for match in re.finditer(r'(?:\b(?:account|acc|a/c|no\.?)\b|#).*?\b(\d[0-9-]{3,17})\b', text, re.IGNORECASE):
            candidates.append(match.group(1).replace('-', ''))
        for match in re.finditer(r'(?:\b(?:account|acc|a/c|no\.?)\b|#)\s*\n\s*\b(\d[0-9-]{3,17})\b', text, re.IGNORECASE):
            candidates.append(match.group(1).replace('-', ''))
            
        valid_candidates = []
        for cand in candidates:
            if len(cand) == 4 and (cand.startswith('20') or cand.startswith('19')):
                continue
            valid_candidates.append(cand)
            
        account_number = max(valid_candidates, key=len) if valid_candidates else None
        self.assertEqual(account_number, "801464408")
        
        beg_match = re.search(r'beginning\s+balance\s*[\s:]\s*([-\$]?\d[\d,]*\.\d{2})', text, re.IGNORECASE)
        self.assertIsNotNone(beg_match)
        beg_bal = Decimal(beg_match.group(1).replace('$', '').replace(',', ''))
        self.assertEqual(beg_bal, Decimal("44180.32"))

class InterbankAndAggregationTests(TestCase):
    def setUp(self):
        # Create a mock upload
        self.upload = StatementUpload.objects.create(status='COMPLETED')

        # Create two bank accounts (e.g. Checking and Savings)
        self.checking = BankAccount.objects.create(
            upload=self.upload,
            bank_name="Chase Checking",
            account_number="1234",
            currency="USD"
        )
        self.savings = BankAccount.objects.create(
            upload=self.upload,
            bank_name="Chase Savings",
            account_number="5678",
            currency="USD"
        )

    def test_interbank_detection_and_aggregates(self):
        # 1. Add normal transactions (non-interbank)
        # Checking: Salary deposit
        Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 8, 10),
            description="Employer payroll deposit",
            amount=Decimal("3000.00")
        )
        # Checking: Groceries payment
        Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 8, 12),
            description="Whole Foods market",
            amount=Decimal("-150.00")
        )

        # 2. Add matching interbank transactions (self-transfers)
        # checking has transfer out of 500 on Aug 15
        checking_outflow = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 8, 15),
            description="Online transfer to acct 5678",
            amount=Decimal("-500.00")
        )
        # savings has matching transfer in of 500 on Aug 16 (within 2-day window)
        savings_inflow = Transaction.objects.create(
            account=self.savings,
            date=datetime.date(2026, 8, 16),
            description="Online transfer from checking",
            amount=Decimal("500.00")
        )

        # 3. Add interbank via sibling account reference (credit card payment references other acct but unmatched pair)
        # savings has a credit card payment outflow referencing checking acct
        cc_payment = Transaction.objects.create(
            account=self.savings,
            date=datetime.date(2026, 8, 20),
            description="Credit Card Payment to acct 1234",
            amount=Decimal("-250.00")
        )

        # Execute interbank detection logic
        detect_interbank_transactions()

        # Refetch from DB to assert
        checking_outflow.refresh_from_db()
        savings_inflow.refresh_from_db()
        cc_payment.refresh_from_db()

        # Check interbank flags
        self.assertTrue(checking_outflow.is_interbank)
        self.assertTrue(savings_inflow.is_interbank)
        self.assertTrue(cc_payment.is_interbank)

        # Assert other transactions are NOT flagged
        self.assertFalse(Transaction.objects.get(description="Whole Foods market").is_interbank)
        self.assertFalse(Transaction.objects.get(description="Employer payroll deposit").is_interbank)

        # Refetch accounts to assert recalculated metrics
        self.checking.refresh_from_db()
        self.savings.refresh_from_db()

        # Checking aggregates check
        # Deposits = 3000.00, Interbank Deposits = 0.00 -> Net Deposits = 3000.00
        # Payments = 650.00 (150 + 500), Interbank Payments = 500.00 -> Net Payments = 150.00
        self.assertEqual(self.checking.total_deposits, Decimal("3000.00"))
        self.assertEqual(self.checking.total_payments, Decimal("650.00"))
        self.assertEqual(self.checking.total_interbank_deposits, Decimal("0.00"))
        self.assertEqual(self.checking.total_interbank_payments, Decimal("500.00"))
        self.assertEqual(self.checking.net_deposits, Decimal("3000.00"))
        self.assertEqual(self.checking.net_payments, Decimal("150.00"))

        # Savings aggregates check
        # Deposits = 500.00, Interbank Deposits = 500.00 -> Net Deposits = 0.00
        # Payments = 250.00, Interbank Payments = 250.00 -> Net Payments = 0.00
        self.assertEqual(self.savings.total_deposits, Decimal("500.00"))
        self.assertEqual(self.savings.total_payments, Decimal("250.00"))
        self.assertEqual(self.savings.total_interbank_deposits, Decimal("500.00"))
        self.assertEqual(self.savings.total_interbank_payments, Decimal("250.00"))
        self.assertEqual(self.savings.net_deposits, Decimal("0.00"))
        self.assertEqual(self.savings.net_payments, Decimal("0.00"))

    def test_statement_keyword_interbank_detection(self):
        # Tests that for statements, account-number references take priority over generic keywords.
        # Pure keywords no longer auto-flag (prevents over-flagging); only for RECONCILIATION uploads.
        # Paired matches via ref + amount/date, unmatched ref gets 'unverified_sibling_reference',
        # fees excluded even with transfer words, pure keywords on stmt not flagged.

        # 1. Paired transfers referencing sibling account numbers (will match via is_referenced)
        tx_sweep_out = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 9, 1),
            description="Sweep Account Out to 5678",
            amount=Decimal("-1000.00")
        )
        tx_sweep_in = Transaction.objects.create(
            account=self.savings,
            date=datetime.date(2026, 9, 1),
            description="Sweep In from 1234",
            amount=Decimal("1000.00")
        )

        # 2. TRNSFR with account ref
        tx_trnsfr_out = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 9, 5),
            description="ONLINE TRNSFR to acct 5678",
            amount=Decimal("-750.00")
        )
        tx_trnsfr_in = Transaction.objects.create(
            account=self.savings,
            date=datetime.date(2026, 9, 6),
            description="TRNSFR from 1234",
            amount=Decimal("750.00")
        )

        # 3. Unmatched sibling reference (references acct num but no matching opposite tx)
        tx_unmatched_ref = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 9, 10),
            description="Daily Sweep to acct 5678",
            amount=Decimal("-5000.00")
        )

        # 4. Pure keyword without any account number reference (should NOT flag on statement)
        tx_pure_keyword = Transaction.objects.create(
            account=self.savings,
            date=datetime.date(2026, 9, 12),
            description="XFER From External Subsidiary",
            amount=Decimal("2000.00")
        )

        # 5. Bank fee containing transfer word - should NOT be interbank (excluded)
        tx_fee = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 9, 15),
            description="Wire Transfer Fee",
            amount=Decimal("-25.00")
        )

        # 6. Regular commercial transaction - not interbank
        tx_regular = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 9, 18),
            description="Staples Office Supplies",
            amount=Decimal("-85.00")
        )

        detect_interbank_transactions()

        tx_sweep_out.refresh_from_db()
        tx_sweep_in.refresh_from_db()
        tx_trnsfr_out.refresh_from_db()
        tx_trnsfr_in.refresh_from_db()
        tx_unmatched_ref.refresh_from_db()
        tx_pure_keyword.refresh_from_db()
        tx_fee.refresh_from_db()
        tx_regular.refresh_from_db()

        # Paired via account ref + amount match get confirmed status
        self.assertTrue(tx_sweep_out.is_interbank)
        self.assertTrue(tx_sweep_in.is_interbank)
        self.assertEqual(tx_sweep_out.interbank_match_status, 'confirmed_account_and_amount')
        self.assertEqual(tx_sweep_in.interbank_match_status, 'confirmed_account_and_amount')

        self.assertTrue(tx_trnsfr_out.is_interbank)
        self.assertTrue(tx_trnsfr_in.is_interbank)
        self.assertEqual(tx_trnsfr_out.interbank_match_status, 'confirmed_account_and_amount')
        self.assertEqual(tx_trnsfr_in.interbank_match_status, 'confirmed_account_and_amount')

        # Unmatched sibling ref gets low confidence unverified status
        self.assertTrue(tx_unmatched_ref.is_interbank)
        self.assertEqual(tx_unmatched_ref.interbank_confidence, 'low')
        self.assertEqual(tx_unmatched_ref.interbank_match_status, 'unverified_sibling_reference')

        # Pure keyword on statement does NOT flag (fixes over-flagging)
        self.assertFalse(tx_pure_keyword.is_interbank)

        # Fee (even with transfer word) and regular txns not flagged
        self.assertFalse(tx_fee.is_interbank)
        self.assertFalse(tx_regular.is_interbank)

    def test_reviewer_confirmed_interbank_flag_survives_recalculation(self):
        reviewed = Transaction.objects.create(
            account=self.checking,
            date=datetime.date(2026, 9, 20),
            description="Reviewed transfer to external account",
            amount=Decimal("-600.00"),
            is_interbank=True,
            interbank_confidence='reviewer',
            interbank_match_status='reviewer_confirmed',
        )

        detect_interbank_transactions()

        reviewed.refresh_from_db()
        self.assertTrue(reviewed.is_interbank)
        self.assertEqual(reviewed.interbank_match_status, 'reviewer_confirmed')


class ProjectDetailModalButtonTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='tester', password='password123')
        self.client.login(username='tester', password='password123')
        self.project = Project.objects.create(name='Test Project', user=self.user)

    def test_first_upload_button_shows_analyze(self):
        from django.urls import reverse
        url = reverse('project_detail', kwargs={'project_id': self.project.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="add-reanalyze-btn">Analyze</button>')
        self.assertNotContains(response, 'Add and Analyze')
        self.assertNotContains(response, 'Analyze as New Batch')

    def test_second_upload_button_shows_add_and_reanalyze(self):
        from django.urls import reverse
        batch = AnalysisBatch.objects.create(project=self.project, name="Batch 1")
        StatementUpload.objects.create(
            project=self.project,
            batch=batch,
            user=self.user,
            file=SimpleUploadedFile("stmt.pdf", b"dummy content"),
            status="COMPLETED"
        )
        url = reverse('project_detail', kwargs={'project_id': self.project.id})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="add-reanalyze-btn">Add and Analyze</button>')
        self.assertContains(response, 'id="add-new-batch-btn">Analyze as New Batch</button>')

class ProjectReviewChatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='reviewer', password='password123')
        self.client.login(username='reviewer', password='password123')
        self.project = Project.objects.create(name='Review Project', user=self.user)
        self.url = reverse('project_detail', kwargs={'project_id': self.project.id})

    def test_new_project_setup_opens_chat_for_project_without_uploads(self):
        setup_response = self.client.get(
            reverse('project_setup', kwargs={'project_id': self.project.id})
        )
        chat_url = f'{reverse("chat_workspace")}?project_id={self.project.id}'

        self.assertEqual(setup_response.status_code, 200)
        self.assertContains(setup_response, f'href="{chat_url}"')
        self.assertContains(setup_response, 'Chat with Cash Proof')

        chat_response = self.client.get(chat_url)

        self.assertEqual(chat_response.status_code, 200)
        self.assertEqual(chat_response.context['default_chat_project_id'], self.project.id)
        self.assertContains(chat_response, 'id="new-chat-project"')
        self.assertContains(chat_response, '＋ New chat')
        self.assertFalse(StatementUpload.objects.filter(project=self.project).exists())

    def test_chat_upload_saves_instructions_and_uses_existing_processing_pipeline(self):
        from unittest.mock import patch

        with patch('analyzer.views.threading.Thread') as thread:
            response = self.client.post(self.url, {
                'review_chat_submit': '1',
                'project': str(self.project.id),
                'source_type': 'RECONCILIATION',
                'message': 'Check for the missing transfer to account ending 1234.',
                'file': SimpleUploadedFile('reconciliation.csv', b'date,description,amount\n'),
            })

        self.assertEqual(response.status_code, 302)
        upload = StatementUpload.objects.get(project=self.project)
        self.assertEqual(upload.source_type, 'RECONCILIATION')
        self.assertEqual(upload.processing_instructions, 'Check for the missing transfer to account ending 1234.')
        self.assertEqual(ProjectChatMessage.objects.filter(project=self.project).count(), 2)
        thread.return_value.start.assert_called_once()

    def test_chat_correction_reprocesses_only_active_batch_documents(self):
        from unittest.mock import patch

        batch = AnalysisBatch.objects.create(project=self.project, name='Batch 1')
        upload = StatementUpload.objects.create(
            project=self.project,
            batch=batch,
            user=self.user,
            file='statements/existing.pdf',
            status='COMPLETED',
            processing_instructions='Initial extraction.',
        )
        account = BankAccount.objects.create(
            project=self.project,
            batch=batch,
            upload=upload,
            bank_name='Example Bank',
            account_number='1234',
        )
        Transaction.objects.create(
            account=account,
            date=datetime.date(2026, 5, 12),
            description='Internal transfer',
            amount=Decimal('-5000.00'),
        )

        with patch('analyzer.views.threading.Thread') as thread:
            response = self.client.post(self.url, {
                'review_chat_submit': '1',
                'project': str(self.project.id),
                'batch_id': str(batch.id),
                'message': 'The May 12 internal transfer is interbank.',
            })

        upload.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(upload.status, 'PENDING')
        self.assertIn('The May 12 internal transfer is interbank.', upload.processing_instructions)
        self.assertFalse(BankAccount.objects.filter(id=account.id).exists())
        self.assertEqual(ProjectChatMessage.objects.filter(project=self.project, batch=batch).count(), 2)
        thread.return_value.start.assert_called_once()

    def test_project_page_exposes_chat_and_moves_direct_upload_to_documents(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="open-review-chat-btn"')
        self.assertContains(response, 'id="manual-account-rows"')
        self.assertContains(response, 'id="add-manual-account-row"')
        self.assertContains(response, 'id="review-chat-sidebar"')
        self.assertContains(response, 'id="review-chat-file-list"')
        self.assertContains(response, 'Check for interbank transfers')
        self.assertContains(response, 'forwarding server rejected a small upload chunk (413)')
        self.assertNotContains(response, 'id="content-review"')
        self.assertNotContains(response, 'id="tab-review"')
        self.assertContains(response, 'Upload without chat')
        self.assertNotContains(response, 'id="add-stmt-btn"')

    def test_chat_message_content_renders_without_preserving_template_indentation(self):
        ProjectChatMessage.objects.create(
            project=self.project,
            user=self.user,
            role='REVIEWER',
            content='check and reconcile',
        )

        response = self.client.get(self.url)

        self.assertContains(
            response,
            '<div class="chat-message-content">check and reconcile</div>',
        )

    def test_project_setup_can_add_multiple_accounts_in_one_submission(self):
        response = self.client.post(
            reverse('project_setup', kwargs={'project_id': self.project.id}),
            {
                'add_account': '1',
                'bank_name': ['First Bank', 'Second Bank'],
                'account_number': ['001234', '005678'],
            },
        )

        self.assertEqual(response.status_code, 302)
        accounts = list(BankAccount.objects.filter(
            project=self.project, is_manual=True
        ).order_by('bank_name'))
        self.assertEqual(len(accounts), 2)
        self.assertEqual(
            [(account.bank_name, account.account_number) for account in accounts],
            [('First Bank', '001234'), ('Second Bank', '005678')],
        )

    def test_project_detail_can_add_multiple_accounts_in_one_submission(self):
        response = self.client.post(
            self.url,
            {
                'add_account': '1',
                'bank_name': ['First Bank', 'Second Bank'],
                'account_number': ['001234', '005678'],
            },
        )

        self.assertEqual(response.status_code, 302)
        accounts = list(BankAccount.objects.filter(
            project=self.project, is_manual=True
        ).order_by('bank_name'))
        self.assertEqual(len(accounts), 2)
        self.assertEqual(
            [(account.bank_name, account.account_number) for account in accounts],
            [('First Bank', '001234'), ('Second Bank', '005678')],
        )

    def test_bulk_account_submission_rejects_partial_rows_without_saving_any(self):
        response = self.client.post(
            self.url,
            {
                'add_account': '1',
                'bank_name': ['Valid Bank', 'Missing account number'],
                'account_number': ['123456', ''],
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(BankAccount.objects.filter(project=self.project).exists())
        self.assertContains(response, 'Account 2')

    def test_chat_chunked_upload_assembles_file_and_uses_existing_pipeline(self):
        import json
        import shutil
        import uuid
        from unittest.mock import patch
        from analyzer.views import CHAT_UPLOAD_CHUNK_SIZE, _chat_upload_directory

        contents = [b'A' * (CHAT_UPLOAD_CHUNK_SIZE + 17), b'date,description,amount\n']
        upload_id = uuid.uuid4()
        staging_directory = _chat_upload_directory(self.user.id, self.project.id, upload_id)
        self.addCleanup(shutil.rmtree, staging_directory, ignore_errors=True)
        start_url = reverse('chat_upload_start', kwargs={'project_id': self.project.id})
        chunk_url = reverse('chat_upload_chunk', kwargs={'project_id': self.project.id})

        response = self.client.post(start_url, json.dumps({
            'upload_id': str(upload_id),
            'files': [
                {'name': 'large statement.pdf', 'size': len(contents[0])},
                {'name': 'statement.csv', 'size': len(contents[1])},
            ],
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)

        for file_index, content in enumerate(contents):
            chunk_count = (len(content) + CHAT_UPLOAD_CHUNK_SIZE - 1) // CHAT_UPLOAD_CHUNK_SIZE
            for chunk_index in range(chunk_count):
                start = chunk_index * CHAT_UPLOAD_CHUNK_SIZE
                response = self.client.post(
                    chunk_url,
                    content[start:start + CHAT_UPLOAD_CHUNK_SIZE],
                    content_type='application/octet-stream',
                    HTTP_X_CHAT_UPLOAD_ID=str(upload_id),
                    HTTP_X_CHAT_FILE_INDEX=str(file_index),
                    HTTP_X_CHAT_CHUNK_INDEX=str(chunk_index),
                )
                self.assertEqual(response.status_code, 200)

        with patch('analyzer.views.threading.Thread') as thread:
            response = self.client.post(self.url, {
                'review_chat_submit': '1',
                'project': str(self.project.id),
                'source_type': 'STATEMENT',
                'message': 'Please review this statement.',
                'chunk_manifest': str(upload_id),
            })

        self.assertEqual(response.status_code, 302)
        uploads = list(StatementUpload.objects.filter(project=self.project).order_by('id'))
        self.assertEqual(len(uploads), len(contents))
        for upload, content in zip(uploads, contents):
            self.addCleanup(upload.file.delete, save=False)
            with upload.file.open('rb') as uploaded_file:
                self.assertEqual(uploaded_file.read(), content)
        self.assertFalse(staging_directory.exists())
        self.assertEqual(ProjectChatMessage.objects.filter(project=self.project).count(), 2)
        thread.return_value.start.assert_called_once()

    def test_chat_upload_start_enforces_file_size_limit(self):
        import json
        from analyzer.views import CHAT_UPLOAD_MAX_FILE_SIZE

        response = self.client.post(
            reverse('chat_upload_start', kwargs={'project_id': self.project.id}),
            json.dumps({
                'upload_id': 'a6f8fe77-1ad9-4c8a-9c86-f8ab7f66a94e',
                'files': [{'name': 'statement.pdf', 'size': CHAT_UPLOAD_MAX_FILE_SIZE + 1}],
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('250 MB', response.json()['error'])

    def test_chat_upload_start_enforces_combined_size_limit(self):
        import json
        from analyzer.views import CHAT_UPLOAD_MAX_FILE_SIZE

        response = self.client.post(
            reverse('chat_upload_start', kwargs={'project_id': self.project.id}),
            json.dumps({
                'upload_id': 'a6f8fe77-1ad9-4c8a-9c86-f8ab7f66a94e',
                'files': [
                    {'name': f'statement-{index}.pdf', 'size': CHAT_UPLOAD_MAX_FILE_SIZE}
                    for index in range(5)
                ],
            }),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('1 GB', response.json()['error'])


class MultiConversationChatTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='chat_user', password='password123')
        self.client.login(username='chat_user', password='password123')
        self.project = Project.objects.create(name='Chat Project', user=self.user)
        self.batch = AnalysisBatch.objects.create(project=self.project, name='Chat batch')
        self.conversation = ChatConversation.objects.create(
            project=self.project,
            user=self.user,
            title='Cash review',
        )
        self.url = reverse('chat_workspace')

    def test_workspace_renders_without_a_selected_conversation(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Your project-aware assistant')
        self.assertNotContains(response, 'id="chat-composer"')
        self.assertContains(response, 'class="chat-page"')
        self.assertEqual(response.content.decode().count('<style>'), 1)
        self.assertContains(response, 'id="main-sidebar-toggle"')
        self.assertContains(response, 'aria-controls="main-navigation"')
        self.assertContains(response, 'body.main-sidebar-collapsed .main-content{margin-left:72px;}')

    def test_new_conversation_has_plain_language_prompts_and_responsive_styles(self):
        response = self.client.get(f'{self.url}?conversation={self.conversation.id}')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Summarize cash flow')
        self.assertContains(response, 'Check account transfers')
        self.assertContains(response, '@media(max-width:700px)')

    def test_chat_attachments_render_with_the_message_that_sent_them(self):
        message = ProjectChatMessage.objects.create(
            project=self.project,
            batch=self.batch,
            conversation=self.conversation,
            user=self.user,
            role='REVIEWER',
            content='Please review this statement.',
        )
        StatementUpload.objects.create(
            project=self.project,
            batch=self.batch,
            conversation=self.conversation,
            chat_message=message,
            file='statements/cash-statement.pdf',
            status='PROCESSING',
        )

        response = self.client.get(f'{self.url}?conversation={self.conversation.id}')

        self.assertContains(response, 'message-attachments')
        self.assertContains(response, 'cash-statement.pdf')
        self.assertContains(response, 'Processing')
        self.assertNotContains(response, 'Earlier files in this chat')

    def test_chat_reply_markdown_is_readable_and_html_is_escaped(self):
        from analyzer.templatetags.custom_filters import readable_chat

        rendered = str(readable_chat(
            '## Review summary\n\n**Found two transfers**:\n'
            '- Between the operating accounts\n\n<script>alert(1)</script>'
        ))

        self.assertIn('<h2>Review summary</h2>', rendered)
        self.assertIn('<strong>Found two transfers</strong>', rendered)
        self.assertIn('<ul><li>Between the operating accounts</li></ul>', rendered)
        self.assertNotIn('**', rendered)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', rendered)
        self.assertNotIn('<script>', rendered)

    def test_workspace_lists_multiple_conversations_and_project_excel_export(self):
        second = ChatConversation.objects.create(
            project=self.project,
            user=self.user,
            title='Second review',
        )
        other_project = Project.objects.create(name='Other project', user=self.user)
        other_conversation = ChatConversation.objects.create(
            project=other_project,
            user=self.user,
            title='Other project review',
        )

        response = self.client.get(f'{self.url}?conversation={self.conversation.id}')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="nav-chat"')
        self.assertContains(response, 'Cash review')
        self.assertContains(response, 'Second review')
        self.assertContains(response, 'Other project review')
        self.assertContains(response, f'data-project-id="{other_project.id}" hidden')
        self.assertContains(response, 'projectSelect.addEventListener(\'change\',filterChats)')
        self.assertContains(response, reverse('download_report', args=[self.project.id]))
        self.assertContains(response, 'all analyzed data in this project')
        self.assertEqual(second.user, self.user)
        self.assertEqual(other_conversation.project, other_project)

    def test_create_chat_is_bound_to_an_owned_project(self):
        response = self.client.post(self.url, {
            'create_chat': '1',
            'project_id': self.project.id,
        })

        created = ChatConversation.objects.exclude(id=self.conversation.id).get()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(created.project, self.project)
        self.assertEqual(created.user, self.user)
        self.assertIsNone(created.batch_id)

    def test_text_message_is_persisted_with_generated_reply(self):
        from unittest.mock import patch

        with patch(
            'analyzer.chat_service.generate_chat_reply',
            return_value='The project has no analyzed transactions yet.',
        ) as generate_reply:
            response = self.client.post(self.url, {
                'send_chat': '1',
                'conversation_id': self.conversation.id,
                'project': self.project.id,
                'message': 'Summarize this project.',
                'source_type': 'STATEMENT',
            })

        self.assertEqual(response.status_code, 302)
        saved = list(self.conversation.messages.order_by('created_at', 'id'))
        self.assertEqual([message.role for message in saved], ['REVIEWER', 'ASSISTANT'])
        self.assertEqual(saved[0].content, 'Summarize this project.')
        self.assertEqual(saved[1].content, 'The project has no analyzed transactions yet.')
        self.assertTrue(all(message.conversation_id == self.conversation.id for message in saved))
        generate_reply.assert_called_once_with(self.conversation)
        chat_response = self.client.get(f'{self.url}?conversation={self.conversation.id}')
        self.assertNotContains(chat_response, '<a class="message-report-link"')

    def test_chat_reply_receives_recent_history_and_project_transaction_context(self):
        from unittest.mock import patch
        from .chat_service import generate_chat_reply

        self.conversation.batch = self.batch
        self.conversation.save(update_fields=['batch'])
        ProjectChatMessage.objects.create(
            project=self.project,
            batch=self.batch,
            conversation=self.conversation,
            user=self.user,
            role='REVIEWER',
            content='Please focus on interbank transfers.',
        )
        ProjectChatMessage.objects.create(
            project=self.project,
            batch=self.batch,
            conversation=self.conversation,
            user=self.user,
            role='ASSISTANT',
            content='I will check transfers.',
        )
        ProjectChatMessage.objects.create(
            project=self.project,
            batch=self.batch,
            conversation=self.conversation,
            user=self.user,
            role='REVIEWER',
            content='Summarize the transaction.',
        )
        account = BankAccount.objects.create(
            project=self.project,
            batch=self.batch,
            bank_name='Example Bank',
            account_number='12345678',
        )
        Transaction.objects.create(
            account=account,
            date=datetime.date(2026, 6, 1),
            description='Internal transfer to operating account',
            amount=Decimal('-125.00'),
            is_interbank=True,
        )
        response = SimpleNamespace(
            content=[SimpleNamespace(type='text', text='A $125 interbank payment was found.')],
            stop_reason='end_turn',
        )

        with override_settings(CLAUDE_MODEL='test-chat-model', CLAUDE_MAX_TOKENS=4096), \
                patch('analyzer.chat_service.PDFStatementParser') as parser_class, \
                patch('analyzer.chat_service._log_claude_usage'):
            parser_class.return_value._build_client.return_value.messages.create.return_value = response
            reply = generate_chat_reply(self.conversation)

        request = parser_class.return_value._build_client.return_value.messages.create.call_args.kwargs
        self.assertEqual(reply, 'A $125 interbank payment was found.')
        self.assertEqual(
            request['messages'],
            [
                {'role': 'user', 'content': 'Please focus on interbank transfers.'},
                {'role': 'assistant', 'content': 'I will check transfers.'},
                {'role': 'user', 'content': 'Summarize the transaction.'},
            ],
        )
        self.assertIn('Chat Project', request['system'])
        self.assertIn('Internal transfer to operating account', request['system'])
        self.assertEqual(request['model'], 'test-chat-model')
        self.assertEqual(request['max_tokens'], 4096)
        self.assertIn(
            'Keep responses concise and focused (aim for under 1200 words)',
            request['system'],
        )
        self.assertIn(
            'reference-first matching; STATEMENT_INTERBANK_REGEX disabled for statements',
            request['system'],
        )

    def test_chat_context_combines_prior_uploads_and_explains_interbank_rules(self):
        from .chat_service import _project_context

        older_upload = StatementUpload.objects.create(
            project=self.project,
            batch=self.batch,
            conversation=self.conversation,
            user=self.user,
            file='statements/prior-statement.pdf',
            status='COMPLETED',
        )
        new_batch = AnalysisBatch.objects.create(
            project=self.project,
            name='Later chat batch',
        )
        newer_upload = StatementUpload.objects.create(
            project=self.project,
            batch=new_batch,
            conversation=self.conversation,
            user=self.user,
            file='statements/new-statement.pdf',
            status='COMPLETED',
        )
        older_account = BankAccount.objects.create(
            project=self.project,
            batch=self.batch,
            upload=older_upload,
            bank_name='First Bank',
            account_number='001234',
            currency='USD',
        )
        newer_account = BankAccount.objects.create(
            project=self.project,
            batch=new_batch,
            upload=newer_upload,
            bank_name='Second Bank',
            account_number='005678',
            currency='USD',
        )
        Transaction.objects.create(
            account=older_account,
            date=datetime.date(2026, 1, 2),
            description='Customer deposit',
            amount=Decimal('100.00'),
        )
        Transaction.objects.create(
            account=newer_account,
            date=datetime.date(2026, 1, 3),
            description='Transfer to sibling account',
            amount=Decimal('-25.00'),
            is_interbank=True,
            interbank_confidence='high',
            interbank_match_status='confirmed_account_and_amount',
        )

        context = _project_context(self.conversation)

        self.assertIn('Cumulative project totals, across every analyzed upload and batch', context)
        self.assertIn(
            'USD: 2 transactions; deposits=100.00; payments=-25.00; interbank rows=1',
            context,
        )
        self.assertIn('prior-statement.pdf', context)
        self.assertIn('new-statement.pdf', context)
        self.assertIn('reference-first matching; STATEMENT_INTERBANK_REGEX disabled for statements', context)
        self.assertIn('Generic transfer keywords alone do NOT flag statements', context)
        self.assertIn("Reviewer-confirmed status is protected (survives recalculation)", context)
        self.assertIn('detect_interbank_transactions()', context)

    def test_uploaded_chat_file_is_attached_to_conversation_and_processed(self):
        from unittest.mock import patch

        with patch('analyzer.views.threading.Thread') as thread:
            response = self.client.post(self.url, {
                'send_chat': '1',
                'conversation_id': self.conversation.id,
                'project': self.project.id,
                'message': 'Review this statement for unusual payments.',
                'source_type': 'STATEMENT',
                'file': SimpleUploadedFile('statement.csv', b'date,description,amount\n'),
            })

        upload = StatementUpload.objects.get(conversation=self.conversation)
        self.addCleanup(upload.file.delete, save=False)
        assistant = self.conversation.messages.get(role='ASSISTANT')
        self.assertEqual(response.status_code, 302)
        self.assertIsNotNone(upload.batch_id)
        self.assertEqual(upload.batch.project_id, self.project.id)
        self.assertEqual(upload.chat_message.content, 'Review this statement for unusual payments.')
        self.assertEqual(assistant.content, 'Analyzing 1 file(s). I’ll respond here when processing is complete.')
        self.assertTrue(assistant.reply_pending)
        self.assertEqual(thread.call_args.kwargs['args'][3], self.conversation.id)
        self.assertEqual(thread.call_args.kwargs['args'][4], assistant.id)
        thread.return_value.start.assert_called_once()

        upload.status = 'COMPLETED'
        upload.save(update_fields=['status'])
        status_response = self.client.get(
            reverse('chat_conversation_status', args=[self.conversation.id])
        )
        self.assertTrue(status_response.json()['is_processing'])

        assistant.content = 'The uploaded statement has been reviewed.'
        assistant.reply_pending = False
        assistant.save(update_fields=['content', 'reply_pending'])
        chat_response = self.client.get(f'{self.url}?conversation={self.conversation.id}')
        report_url = (
            f'{reverse("download_report", args=[self.project.id])}'
            f'?batch_id={upload.batch_id}'
        )
        self.assertContains(chat_response, f'href="{report_url}"')
        self.assertContains(chat_response, 'Export report')

    def test_conversation_and_status_are_not_visible_to_another_user(self):
        other_user = User.objects.create_user(username='other_chat_user', password='password123')
        other_project = Project.objects.create(name='Other Project', user=other_user)
        other_conversation = ChatConversation.objects.create(
            project=other_project,
            user=other_user,
            title='Private review',
        )

        response = self.client.get(f'{self.url}?conversation={other_conversation.id}')
        status_response = self.client.get(
            reverse('chat_conversation_status', args=[other_conversation.id])
        )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(status_response.status_code, 404)


class ExcelReportGenerationTests(TestCase):
    def setUp(self):
        import tempfile
        self.user = User.objects.create_user(username='report_user', password='password123')
        self.project = Project.objects.create(name='Report Project', user=self.user)
        self.batch = AnalysisBatch.objects.create(project=self.project, name="Batch 1")
        self.upload = StatementUpload.objects.create(
            project=self.project,
            batch=self.batch,
            user=self.user,
            file=SimpleUploadedFile("stmt.pdf", b"dummy content"),
            status="COMPLETED"
        )
        self.acc = BankAccount.objects.create(
            project=self.project,
            batch=self.batch,
            upload=self.upload,
            bank_name="Test Bank",
            account_number="1234567890",
            beginning_balance=Decimal("1000.00"),
            ending_balance=Decimal("1500.00"),
            total_deposits=Decimal("800.00"),
            total_payments=Decimal("300.00"),
            start_date=datetime.date(2026, 1, 1),
            end_date=datetime.date(2026, 1, 31)
        )

    def test_generate_excel_report_without_cleared_status(self):
        import tempfile
        import os
        from analyzer.reports import generate_excel_report

        Transaction.objects.create(
            account=self.acc,
            date=datetime.date(2026, 1, 15),
            description="Sample deposit",
            amount=Decimal("800.00"),
        )
        Transaction.objects.create(
            account=self.acc,
            date=datetime.date(2026, 1, 20),
            description="Sample payment",
            amount=Decimal("-300.00"),
        )

        with tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx') as tmp:
            tmp_path = tmp.name

        try:
            generate_excel_report([self.acc], tmp_path)
            self.assertTrue(os.path.exists(tmp_path))
            self.assertGreater(os.path.getsize(tmp_path), 0)

            import openpyxl
            wb = openpyxl.load_workbook(tmp_path)
            ws_summary = wb["Executive Summary"]
            summary_values = [cell.value for row in ws_summary.iter_rows() for cell in row if cell.value]
            self.assertNotIn("Cleared Transactions Total", summary_values)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_generate_excel_report_with_cleared_status(self):
        import tempfile
        import os
        from analyzer.reports import generate_excel_report

        Transaction.objects.create(
            account=self.acc,
            date=datetime.date(2026, 1, 15),
            description="Cleared deposit",
            amount=Decimal("800.00"),
            cleared_status="cleared"
        )
        Transaction.objects.create(
            account=self.acc,
            date=datetime.date(2026, 1, 20),
            description="Uncleared payment",
            amount=Decimal("-300.00"),
            cleared_status="uncleared"
        )

        self.upload.source_type = "RECONCILIATION"
        self.upload.save()

        with tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx') as tmp:
            tmp_path = tmp.name

        try:
            generate_excel_report([self.acc], tmp_path)
            self.assertTrue(os.path.exists(tmp_path))
            self.assertGreater(os.path.getsize(tmp_path), 0)

            import openpyxl
            wb = openpyxl.load_workbook(tmp_path)
            ws_summary = wb["Executive Summary"]
            summary_values = [cell.value for row in ws_summary.iter_rows() for cell in row if cell.value]
            self.assertIn("Total Cleared Transactions", summary_values)
            self.assertIn("Total Uncleared Transactions", summary_values)
            self.assertNotIn("Cleared extracted rows vs printed totals", summary_values)
            self.assertNotIn("Extraction Check (transaction rows)", summary_values)
            self.assertIn("PASS", summary_values)
            self.assertFalse(any("calculated" in str(v).lower() for v in summary_values if isinstance(v, str)))

            # Check individual account sheet
            acc_sheet = [s for s in wb.sheetnames if s not in ("Executive Summary", "Transaction Details")][0]
            acc_values = [cell.value for row in wb[acc_sheet].iter_rows() for cell in row if cell.value]
            self.assertIn("Cleared Deposits and Credits", acc_values)
            self.assertIn("Uncleared Checks and Payments", acc_values)
            self.assertNotIn("Step 1 calculated", acc_values)
            self.assertNotIn("Step 1 printed", acc_values)
            self.assertNotIn("Step 2 calculated", acc_values)
            self.assertNotIn("Step 2 printed", acc_values)
            self.assertNotIn("Step 3 calculated", acc_values)
            self.assertNotIn("Step 3 printed", acc_values)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)


