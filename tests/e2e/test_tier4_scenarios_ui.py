import re
import time
import unittest

import httpx

from tests.e2e.helpers import (
    CDPBrowser,
    TempAuditDB,
    UvicornShimServer,
)


class TestTier4ScenariosUI(unittest.TestCase):
    """Tier 4: 6 real-world IT service desk scenarios in headless Edge CDP (T4-01 .. T4-06)."""

    def _start_env(self, *, step_delay: float = 0.14) -> tuple[TempAuditDB, UvicornShimServer, CDPBrowser]:
        db_ctx = TempAuditDB()
        db_ctx.__enter__()
        self.addCleanup(db_ctx.__exit__, None, None, None)

        server = UvicornShimServer(db_ctx.db_path, upload_dir=db_ctx.upload_dir, step_delay=step_delay)
        self.addCleanup(server.stop)
        server.start()

        browser = CDPBrowser()
        self.addCleanup(browser.close)
        browser.start()
        return db_ctx, server, browser

    def _assistant_count(self, browser: CDPBrowser) -> int:
        return int(
            browser.eval_js(
                "document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)').length"
            )
            or 0
        )

    def _wait_for_new_assistant(self, browser: CDPBrowser, prev_count: int, timeout: float = 15.0) -> None:
        browser.wait_for(
            f"document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)').length > {prev_count}",
            timeout=timeout,
        )

    def _click_feedback_in_last_message(self, browser: CDPBrowser, direction: str) -> None:
        is_down = direction == "down"
        emoji = "👎" if is_down else "👍"
        ok = browser.eval_js(
            f"""
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const msg = msgs[msgs.length - 1];
            if (!msg) return false;
            const btns = Array.from(msg.querySelectorAll('button'));
            const target = btns.find(b => {{
              const fb = (b.dataset.feedback || b.dataset.vote || '').toLowerCase();
              const label = ((b.getAttribute('aria-label') || '') + ' ' + (b.title || '') + ' ' + b.textContent).toLowerCase();
              if (fb === {direction!r}) return true;
              if ({'true' if is_down else 'false'}) return b.textContent.includes({emoji!r}) || label.includes('down') || label.includes('unhelpful');
              return b.textContent.includes({emoji!r}) || label.includes('up') || label.includes('helpful');
            }});
            if (!target) return false;
            target.click();
            return true;
            """
        )
        self.assertTrue(ok, f"Could not find {direction} feedback button in last assistant message")

    def _click_escalate_in_last_message(self, browser: CDPBrowser) -> None:
        ok = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const msg = msgs[msgs.length - 1];
            if (!msg) return false;
            const btns = Array.from(msg.querySelectorAll('button'));
            const target = btns.find(b => /escalate|ticket/i.test((b.textContent || '') + ' ' + (b.getAttribute('aria-label') || '')));
            if (!target) return false;
            target.click();
            return true;
            """
        )
        self.assertTrue(ok, "Could not find Escalate to IT Ticket button in last assistant message")

    def test_T4_01_remote_employee_vpn_streaming_and_citation_inspection(self):
        _, server, browser = self._start_env(step_delay=0.14)
        browser.navigate(server.base_url)

        prev_count = self._assistant_count(browser)
        browser.submit_chat("How do I connect to the company VPN?")

        # UI-1: Observe progressive pipeline steps & #trace BEFORE final assistant bubble renders
        seen_trace_texts: set[str] = set()
        seen_step_indices: set[int] = set()
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            snapshot = browser.eval_js(
                """
                const doneMsgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)').length;
                const traceTexts = Array.from(document.querySelectorAll('#trace .trace-item'))
                  .map(el => (el.textContent || '').trim())
                  .filter(t => t && !t.includes('Starting LangGraph workflow'));
                const activeStepIndices = Array.from(document.querySelectorAll('.flow-steps .flow-step')).map((el, idx) => {
                  const cls = el.className;
                  const st = el.dataset.status || el.dataset.state || el.getAttribute('aria-current') || '';
                  return (cls !== 'flow-step' || st !== '') ? idx : -1;
                }).filter(idx => idx >= 0);
                return { doneMsgs, traceTexts, activeStepIndices };
                """
            )
            if snapshot["doneMsgs"] > prev_count:
                break
            seen_trace_texts.update(snapshot["traceTexts"])
            seen_step_indices.update(snapshot["activeStepIndices"])
            browser.drain_events(0.03)

        self._wait_for_new_assistant(browser, prev_count)
        self.assertGreaterEqual(
            len(seen_trace_texts),
            2,
            f"Expected >= 2 live server-emitted #trace .trace-item updates before final answer completed; saw={sorted(seen_trace_texts)}",
        )
        self.assertGreaterEqual(
            len(seen_step_indices),
            2,
            f"Expected >= 2 left 01-06 .flow-step transitions before final answer completed; saw={sorted(seen_step_indices)}",
        )

        source_label = browser.eval_js("document.getElementById('sourceUsed').textContent.trim()")
        self.assertEqual(source_label, "Private KB")

        # UI-2: Citation filename normalized (no \) and click toggles excerpt
        cite_info = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const msg = msgs[msgs.length - 1];
            const chip = msg.querySelector('.citations .cite-chip');
            return chip ? { text: chip.textContent.trim(), msgTextBefore: msg.querySelector('.citations').innerText } : null;
            """
        )
        self.assertIsNotNone(cite_info)
        self.assertIn("company_it_handbook.md", cite_info["text"])
        self.assertNotIn("\\", cite_info["text"])

        # Click citation chip -> excerpt expands visibly
        expanded_click = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const chip = msgs[msgs.length - 1]?.querySelector('.citations .cite-chip');
            if (!chip) return false;
            chip.click();
            return true;
            """
        )
        self.assertTrue(expanded_click, "Could not find citation chip to expand")
        browser.wait_for(
            """
            (() => {
              const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
              const c = msgs[msgs.length - 1]?.querySelector('.citations');
              if (!c) return false;
              const hasText = c.innerText.includes('portal.jaadu.internal') || c.innerText.includes('Jaadu Secure VPN');
              if (!hasText) return false;
              const candidates = Array.from(c.querySelectorAll('.cite-snippet, .cite-excerpt, .citation-snippet, .excerpt, pre, p, div'))
                .filter(el => ((el.textContent || '').includes('portal.jaadu.internal') || (el.textContent || '').includes('Jaadu Secure VPN')) && !el.querySelector('.cite-chip'));
              if (candidates.length === 0) return true;
              return candidates.some(el => {
                const style = getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden' && style.maxHeight !== '0px';
              });
            })()
            """
        )

        # Click again -> excerpt collapses
        collapsed_click = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const chip = msgs[msgs.length - 1]?.querySelector('.citations .cite-chip');
            if (!chip) return false;
            chip.click();
            return true;
            """
        )
        self.assertTrue(collapsed_click, "Could not find citation chip to collapse")
        browser.wait_for(
            """
            (() => {
              const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
              const c = msgs[msgs.length - 1]?.querySelector('.citations');
              if (!c) return false;
              const candidates = Array.from(c.querySelectorAll('.cite-snippet, .cite-excerpt, .citation-snippet, .excerpt, pre, p, div'))
                .filter(el => (el.textContent || '').includes('portal.jaadu.internal') && !el.querySelector('.cite-chip'));
              if (candidates.length === 0) return !c.innerText.includes('portal.jaadu.internal');
              return candidates.every(el => {
                const style = getComputedStyle(el);
                const rect = el.getBoundingClientRect();
                return rect.height === 0
                  || el.offsetParent === null
                  || style.display === 'none'
                  || style.visibility === 'hidden'
                  || style.maxHeight === '0px'
                  || !el.innerText.includes('portal.jaadu.internal');
              });
            })()
            """
        )
        browser.assert_no_errors()

    def test_T4_02_department_outage_feedback_and_ticket_escalation(self):
        _, server, browser = self._start_env(step_delay=0.05)
        browser.navigate(server.base_url)

        prev_count = self._assistant_count(browser)
        browser.submit_chat(
            "Company-wide email outage: no one can send or receive Outlook emails and #it-alerts has no update"
        )
        self._wait_for_new_assistant(browser, prev_count)

        # UI-4: Submit thumbs-up feedback
        self._click_feedback_in_last_message(browser, "up")
        fb_deadline = time.monotonic() + 5.0
        analytics_after_fb = None
        while time.monotonic() < fb_deadline:
            analytics_after_fb = httpx.get(f"{server.base_url}/api/audit", timeout=5.0).json()
            logs = analytics_after_fb.get("recent_logs") or []
            if logs and logs[0].get("feedback") == "up":
                break
            browser.drain_events(0.05)
        self.assertIsNotNone(analytics_after_fb)
        self.assertEqual(analytics_after_fb["recent_logs"][0]["feedback"], "up")

        # UI-5: One-click Escalate to IT Ticket -> .ticket-card confirmation
        self._click_escalate_in_last_message(browser)
        browser.wait_for("document.querySelectorAll('.ticket-card').length >= 1")
        card_text = browser.eval_js("document.querySelector('.ticket-card').innerText")
        self.assertTrue("P1" in card_text or "P2" in card_text, f"Expected P1/P2 in ticket card: {card_text}")
        self.assertTrue(
            ("15 minutes" in card_text and "4 hours" in card_text)
            or ("1 hour" in card_text and "8 hours" in card_text),
            f"Expected canonical P1/P2 SLA in ticket card: {card_text}",
        )
        self.assertTrue(
            "oncall@jaadu.com" in card_text or "m365admin@jaadu.com" in card_text,
            f"Expected runbook contact in ticket card: {card_text}",
        )

        analytics = httpx.get(f"{server.base_url}/api/audit", timeout=5.0).json()
        self.assertEqual(len(analytics["recent_tickets"]), 1)
        browser.assert_no_errors()

    def test_T4_03_lost_mfa_multiturn_citation_and_new_chat_reset(self):
        _, server, browser = self._start_env(step_delay=0.04)
        browser.navigate(server.base_url)

        # Turn 1
        c0 = self._assistant_count(browser)
        browser.submit_chat("I lost my phone with the Jaadu Authenticator MFA app.")
        self._wait_for_new_assistant(browser, c0)

        # Turn 2 (same session)
        c1 = self._assistant_count(browser)
        browser.submit_chat("What exact details do I need to verify my identity?")
        self._wait_for_new_assistant(browser, c1)
        turn2_text = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            return msgs[msgs.length - 1].innerText;
            """
        )
        self.assertIn("employee ID", turn2_text)
        self.assertIn("manager's name", turn2_text)

        # Inspect citation on Turn 2
        cite_title = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const chip = msgs[msgs.length - 1].querySelector('.citations .cite-chip');
            if (chip) chip.click();
            return chip ? chip.textContent.trim() : '';
            """
        )
        self.assertTrue(cite_title)
        self.assertNotIn("\\", cite_title)

        # UI-3: Click New Chat (#clearChat) -> resets UI and backend session
        browser.click("#clearChat")
        browser.wait_for(
            """
            document.querySelectorAll('#chat .message.user').length === 0
            && document.getElementById('sourceUsed').textContent.trim() === '—'
            && document.querySelectorAll('#trace .trace-item').length === 0
            """
        )

        # Turn 3 in fresh session must not remember MFA
        c2 = self._assistant_count(browser)
        browser.submit_chat("What was I just asking about?")
        self._wait_for_new_assistant(browser, c2)
        turn3_text = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            return msgs[msgs.length - 1].innerText;
            """
        )
        self.assertNotIn("employee ID", turn3_text)
        self.assertNotIn("mfa", turn3_text.lower())
        browser.assert_no_errors()

    def test_T4_04_unapproved_software_p4_it_security_ticket(self):
        _, server, browser = self._start_env(step_delay=0.04)
        browser.navigate(server.base_url)

        c0 = self._assistant_count(browser)
        browser.submit_chat("I need to install Figma Desktop which is not in the Software Portal; my manager approved via email.")
        self._wait_for_new_assistant(browser, c0)

        self._click_escalate_in_last_message(browser)
        browser.wait_for("document.querySelectorAll('.ticket-card').length >= 1")
        card_text = browser.eval_js("document.querySelector('.ticket-card').innerText")
        self.assertIn("P4", card_text)
        self.assertIn("1 business day", card_text)
        self.assertIn("5 business days", card_text)
        self.assertIn("IT Security", card_text)
        self.assertIn("security@jaadu.com", card_text)

        analytics = httpx.get(f"{server.base_url}/api/audit", timeout=5.0).json()
        self.assertEqual(analytics["recent_tickets"][0]["priority"], "P4")
        self.assertEqual(analytics["recent_tickets"][0]["assigned_team"], "IT Security")
        browser.assert_no_errors()

    def test_T4_05_insufficient_evidence_downvote_escalate_analytics_modal(self):
        _, server, browser = self._start_env(step_delay=0.05)
        browser.navigate(server.base_url)

        c0 = self._assistant_count(browser)
        browser.submit_chat("What is Rig-Z99 BIOS unlock code?")
        self._wait_for_new_assistant(browser, c0)

        self.assertEqual(browser.eval_js("document.getElementById('sourceUsed').textContent.trim()"), "Insufficient Evidence")

        # UI-4: Downvote
        self._click_feedback_in_last_message(browser, "down")
        browser.wait_for(
            """
            (() => {
              const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
              const m = msgs[msgs.length - 1];
              return !!m.querySelector('button.active, button.fb-active, button.selected, button.is-active, button.voted, button[aria-pressed="true"], button[data-voted]');
            })()
            """
        )

        # UI-5: Escalate
        self._click_escalate_in_last_message(browser)
        browser.wait_for("document.querySelectorAll('.ticket-card').length >= 1")

        # UI-6: Open #analyticsModal from .topbar-right
        opened = browser.eval_js(
            """
            const btns = Array.from(document.querySelectorAll('.topbar-right button'));
            const ab = btns.find(b => /analytics/i.test((b.textContent || '') + ' ' + (b.title || '') + ' ' + (b.getAttribute('aria-label') || '')));
            if (!ab) return false;
            ab.click();
            return true;
            """
        )
        self.assertTrue(opened, "Could not find Analytics button in .topbar-right")
        browser.wait_for("!document.getElementById('analyticsModal').classList.contains('hidden')")
        browser.wait_for("document.getElementById('analyticsModal').innerText.includes('Rig-Z99')")

        modal_text = browser.eval_js("document.getElementById('analyticsModal').innerText")
        self.assertIsNotNone(re.search(r"\b0(\.0)?%", modal_text), f"Expected 0%/0.0% deflection rate in modal: {modal_text}")
        self.assertIn("Rig-Z99", modal_text)
        total_match = re.search(
            r"(?:total\s+queries[^0-9a-zA-Z]{0,10}([1-9]\d*)|([1-9]\d*)\s+total\s+queries)",
            modal_text,
            flags=re.IGNORECASE,
        )
        self.assertIsNotNone(
            total_match,
            f"Expected Total Queries count >= 1 in analytics modal: {modal_text}",
        )
        browser.assert_no_errors()

    def test_T4_06_external_vendor_outage_web_fallback_and_analytics_close(self):
        _, server, browser = self._start_env(step_delay=0.05)
        browser.navigate(server.base_url)

        c0 = self._assistant_count(browser)
        browser.submit_chat("What is the latest Microsoft Teams outage guidance?")
        self._wait_for_new_assistant(browser, c0)

        self.assertEqual(browser.eval_js("document.getElementById('sourceUsed').textContent.trim()"), "Web Search")
        trace_text = browser.eval_js("document.getElementById('trace').innerText")
        self.assertIn("Tavily", trace_text)

        web_cite = browser.eval_js(
            """
            const msgs = document.querySelectorAll('#chat .message.assistant:not(.welcome-message):not(.thinking-message)');
            const chip = msgs[msgs.length - 1].querySelector('.citations a, .citations .cite-chip');
            return chip ? { href: chip.getAttribute('href') || '', text: chip.textContent.trim() } : null;
            """
        )
        self.assertIsNotNone(web_cite)

        # Open #analyticsModal and then close it
        opened = browser.eval_js(
            """
            const btns = Array.from(document.querySelectorAll('.topbar-right button'));
            const ab = btns.find(b => /analytics/i.test((b.textContent || '') + ' ' + (b.title || '') + ' ' + (b.getAttribute('aria-label') || '')));
            if (!ab) return false;
            ab.click();
            return true;
            """
        )
        self.assertTrue(opened, "Could not find Analytics button in .topbar-right")
        browser.wait_for(
            "(() => { const m = document.getElementById('analyticsModal'); return !!m && !m.classList.contains('hidden'); })()"
        )
        browser.wait_for("document.getElementById('analyticsModal').innerText.includes('Teams')")

        # Close via close button inside #analyticsModal
        closed = browser.eval_js(
            """
            const closeBtn = document.querySelector('#analyticsModal .modal-close, #analyticsModal .close-btn, #analyticsModal [aria-label*="close" i], #closeAnalytics');
            if (!closeBtn) return false;
            closeBtn.click();
            return true;
            """
        )
        self.assertTrue(closed, "Could not find close button inside #analyticsModal")
        browser.wait_for("document.getElementById('analyticsModal').classList.contains('hidden')")
        browser.assert_no_errors()


if __name__ == "__main__":
    unittest.main()
