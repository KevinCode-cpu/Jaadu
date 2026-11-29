import unittest
from types import SimpleNamespace
from unittest.mock import patch

from langchain_core.documents import Document

from app.rag.state import AgentState, EvidenceGrade, RouteDecision
from app.rag.workflow import (
    PIPELINE_STEP_MAP,
    _format_chat_history,
    agent_graph,
    ask,
    search_web,
    stream_ask,
)


class FakeStructuredRunnable:
    def __init__(self, schema, parent_llm):
        self.schema = schema
        self.parent_llm = parent_llm

    def invoke(self, prompt: str):
        self.parent_llm.prompts.append((self.schema.__name__, prompt))
        if self.schema is RouteDecision:
            route = self.parent_llm.route
            return RouteDecision(route=route)
        if self.schema is EvidenceGrade:
            if self.parent_llm.grades:
                grade = self.parent_llm.grades.pop(0)
            else:
                grade = "weak"
            return EvidenceGrade(grade=grade)
        raise ValueError(f"Unsupported schema: {self.schema}")


class FakeLLM:
    def __init__(
        self,
        route: str = "kb",
        grades: list[str] | None = None,
        rewrite_text: str = "macOS AnyConnect VPN setup guide",
        answer_text: str = "Grounded test answer.",
    ):
        self.route = route
        self.grades = list(grades or [])
        self.rewrite_text = rewrite_text
        self.answer_text = answer_text
        self.prompts: list[tuple[str, str]] = []

    def with_structured_output(self, schema, method="json_mode"):
        return FakeStructuredRunnable(schema, self)

    def invoke(self, prompt: str):
        if "Rewrite this IT support question" in prompt:
            self.prompts.append(("rewrite_query", prompt))
            return SimpleNamespace(content=self.rewrite_text)
        if "Private KB:" in prompt:
            self.prompts.append(("generate_from_kb", prompt))
        elif "Web evidence:" in prompt:
            self.prompts.append(("generate_from_web", prompt))
        else:
            self.prompts.append(("direct_answer", prompt))
        return SimpleNamespace(content=self.answer_text)


class FakeRetriever:
    def __init__(self, docs: list[Document]):
        self.docs = docs
        self.queries: list[str] = []

    def invoke(self, query: str):
        self.queries.append(query)
        return self.docs


class FakeWebSearch:
    def __init__(self, result):
        self.result = result
        self.queries: list[str] = []

    def invoke(self, payload: dict):
        self.queries.append(payload.get("query", ""))
        return self.result


class TestWorkflowM2(unittest.TestCase):
    def test_agent_state_and_pipeline_step_map_contracts(self):
        expected_fields = {
            "question",
            "current_query",
            "kb_docs",
            "web_results",
            "kb_grade",
            "web_grade",
            "answer",
            "source_used",
            "retry_count",
            "trace",
            "citations",
            "session_id",
            "chat_history",
        }
        self.assertTrue(expected_fields.issubset(set(AgentState.__annotations__.keys())))
        self.assertEqual(RouteDecision(route="kb").route, "kb")
        self.assertEqual(EvidenceGrade(grade="good").grade, "good")

        expected_nodes = {
            "route_question": "01",
            "retrieve_kb": "02",
            "grade_kb": "03",
            "search_web": "04",
            "grade_web": "03",
            "rewrite_query": "05",
            "generate_from_kb": "06",
            "generate_from_web": "06",
            "direct_answer": "06",
            "insufficient": "06",
        }
        self.assertEqual(set(PIPELINE_STEP_MAP.keys()), set(expected_nodes.keys()))
        for node, step in expected_nodes.items():
            self.assertEqual(PIPELINE_STEP_MAP[node]["step"], step)
            self.assertTrue(PIPELINE_STEP_MAP[node]["label"])

    def test_format_chat_history_behavior(self):
        self.assertEqual(_format_chat_history(None), "")
        self.assertEqual(_format_chat_history([]), "")
        self.assertEqual(_format_chat_history([{"role": "user", "content": "   "}]), "")
        self.assertEqual(_format_chat_history([{"role": "user", "content": "hi"}], max_messages=0), "")

        history = [
            {"role": "user", "content": f"msg {i}"} if i % 2 == 0 else {"role": "assistant", "content": f"msg {i}"}
            for i in range(10)
        ]
        formatted = _format_chat_history(history, max_messages=4)
        self.assertTrue(formatted.startswith("Recent conversation history:\n"))
        self.assertNotIn("msg 5", formatted)
        self.assertIn("User: msg 6", formatted)
        self.assertIn("Assistant: msg 7", formatted)
        self.assertIn("User: msg 8", formatted)
        self.assertIn("Assistant: msg 9", formatted)

    def test_ask_backward_compatible_single_arg_direct_route(self):
        fake_llm = FakeLLM(route="direct", answer_text="Hello! How can I help with IT today?")
        with patch("app.rag.workflow.llm", return_value=fake_llm):
            result = ask("hello")

        self.assertEqual(result["question"], "hello")
        self.assertEqual(result["current_query"], "hello")
        self.assertEqual(result["source_used"], "direct")
        self.assertEqual(result["answer"], "Hello! How can I help with IT today?")
        self.assertEqual(result["citations"], [])
        self.assertEqual(result["session_id"], "")
        self.assertEqual(result["chat_history"], [])
        self.assertGreaterEqual(len(result["trace"]), 2)

    def test_kb_citations_windows_posix_fallback_snippets_and_dedup(self):
        docs = [
            Document(
                page_content="Reset password via https://id.company.local",
                metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
            ),
            Document(
                page_content="   Reset password via https://id.company.local  \n",
                metadata={"source": r"data\sample_kb\company_it_handbook.md"},
            ),
            Document(
                page_content="MFA requires authenticator approval on corporate devices.",
                metadata={"source": r"C:\Users\satya\Desktop\Jaadu\data\sample_kb\company_it_handbook.md"},
            ),
            Document(
                page_content="Use Cisco AnyConnect profile vpn.company.com.",
                metadata={"source": "/var/docs/vpn_guide.md"},
            ),
            Document(
                page_content="Contact Service Desk extension 4357.",
                metadata={},
            ),
            Document(
                page_content="Fallback when source is empty string.",
                metadata={"source": ""},
            ),
            Document(
                page_content="Fallback when source is None.",
                metadata={"source": None},
            ),
        ]
        fake_llm = FakeLLM(route="kb", grades=["good"], answer_text="From KB.")
        fake_retriever = FakeRetriever(docs)

        with (
            patch("app.rag.workflow.llm", return_value=fake_llm),
            patch("app.rag.workflow.get_retriever", return_value=fake_retriever),
        ):
            result = ask("How do I reset my password?")

        self.assertEqual(result["source_used"], "private_kb")
        citations = result["citations"]
        self.assertEqual(len(citations), 6)

        for c in citations:
            self.assertEqual(c["type"], "private_kb")
            self.assertEqual(c["url"], "")
            self.assertNotIn("\\", c["title"])
            self.assertNotIn("/", c["title"])
            self.assertIn("snippet", c)
            self.assertTrue(c["snippet"])

        self.assertEqual(citations[0]["title"], "company_it_handbook.md")
        self.assertEqual(citations[0]["snippet"], "Reset password via https://id.company.local")
        self.assertEqual(citations[1]["title"], "company_it_handbook.md")
        self.assertEqual(
            citations[1]["snippet"],
            "MFA requires authenticator approval on corporate devices.",
        )
        self.assertEqual(citations[2]["title"], "vpn_guide.md")
        self.assertEqual(citations[3]["title"], "Private KB")
        self.assertEqual(citations[4]["title"], "Private KB")
        self.assertEqual(citations[5]["title"], "Private KB")

    def test_web_fallback_citations_include_snippet(self):
        fake_llm = FakeLLM(route="kb", grades=["weak", "good"], answer_text="Web answer.")
        fake_retriever = FakeRetriever([Document(page_content="unrelated", metadata={"source": "a.md"})])
        fake_web = FakeWebSearch(
            {
                "answer": "Summary",
                "results": [
                    {
                        "title": "Vendor KB Article",
                        "url": "https://vendor.example.com/vpn",
                        "content": "Install AnyConnect 5.1 and connect to gateway.",
                    },
                    {
                        "title": "",
                        "url": "https://docs.example.com/fallback-title",
                        "content": "Secondary web snippet.",
                    },
                ],
            }
        )

        with (
            patch("app.rag.workflow.llm", return_value=fake_llm),
            patch("app.rag.workflow.get_retriever", return_value=fake_retriever),
            patch("app.rag.workflow.web_search_tool", return_value=fake_web),
        ):
            result = ask("How to configure vendor VPN client?")

        self.assertEqual(result["source_used"], "web_search")
        self.assertEqual(
            result["citations"],
            [
                {
                    "title": "Vendor KB Article",
                    "url": "https://vendor.example.com/vpn",
                    "type": "web",
                    "snippet": "Install AnyConnect 5.1 and connect to gateway.",
                },
                {
                    "title": "https://docs.example.com/fallback-title",
                    "url": "https://docs.example.com/fallback-title",
                    "type": "web",
                    "snippet": "Secondary web snippet.",
                },
            ],
        )

    def test_insufficient_evidence_after_retry_clears_stale_web_citations(self):
        fake_llm = FakeLLM(
            route="kb",
            grades=["weak", "weak", "weak", "weak"],
            rewrite_text="rewritten specific IT query",
        )
        fake_retriever = FakeRetriever([Document(page_content="irrelevant", metadata={"source": "a.md"})])
        fake_web = FakeWebSearch(
            {
                "answer": "Weak match",
                "results": [
                    {
                        "title": "Stale Result",
                        "url": "https://stale.example.com",
                        "content": "Stale snippet that must not survive insufficient.",
                    }
                ],
            }
        )

        with (
            patch("app.rag.workflow.llm", return_value=fake_llm),
            patch("app.rag.workflow.get_retriever", return_value=fake_retriever),
            patch("app.rag.workflow.web_search_tool", return_value=fake_web),
        ):
            result = ask("Unknown obscure issue")

        self.assertEqual(result["source_used"], "insufficient_evidence")
        self.assertEqual(result["retry_count"], 1)
        self.assertEqual(result["current_query"], "rewritten specific IT query")
        self.assertEqual(fake_retriever.queries, ["Unknown obscure issue", "rewritten specific IT query"])
        self.assertEqual(result["citations"], [])

    def test_chat_history_propagated_across_prompts_and_omitted_when_empty(self):
        history = [
            {"role": "user", "content": "How do I install AnyConnect?"},
            {"role": "assistant", "content": "Download it from the IT portal."},
        ]

        # 1. KB path with history
        kb_llm = FakeLLM(route="kb", grades=["good"], answer_text="On macOS open DMG.")
        kb_retriever = FakeRetriever([Document(page_content="macOS DMG instructions", metadata={"source": "vpn.md"})])
        with (
            patch("app.rag.workflow.llm", return_value=kb_llm),
            patch("app.rag.workflow.get_retriever", return_value=kb_retriever),
        ):
            res_kb = ask("What about on macOS?", session_id="sess-1", chat_history=history)

        self.assertEqual(res_kb["session_id"], "sess-1")
        self.assertEqual(res_kb["chat_history"], history)
        kb_prompt_map = dict(kb_llm.prompts)
        for stage in ("RouteDecision", "EvidenceGrade", "generate_from_kb"):
            self.assertIn("Recent conversation history:", kb_prompt_map[stage])
            self.assertIn("How do I install AnyConnect?", kb_prompt_map[stage])

        # 2. Web + rewrite path with history
        web_llm = FakeLLM(
            route="kb",
            grades=["weak", "weak", "weak", "good"],
            rewrite_text="AnyConnect macOS installation steps",
            answer_text="Follow vendor macOS steps.",
        )
        web_retriever = FakeRetriever([Document(page_content="empty", metadata={"source": "vpn.md"})])
        fake_web = FakeWebSearch(
            {
                "results": [
                    {"title": "Cisco macOS", "url": "https://cisco.example.com", "content": "macOS pkg steps"}
                ]
            }
        )
        with (
            patch("app.rag.workflow.llm", return_value=web_llm),
            patch("app.rag.workflow.get_retriever", return_value=web_retriever),
            patch("app.rag.workflow.web_search_tool", return_value=fake_web),
        ):
            ask("What about on macOS?", session_id="sess-1", chat_history=history)

        web_prompts_by_stage: dict[str, list[str]] = {}
        for stage, prompt in web_llm.prompts:
            web_prompts_by_stage.setdefault(stage, []).append(prompt)

        self.assertIn("Recent conversation history:", web_prompts_by_stage["rewrite_query"][0])
        self.assertIn("Download it from the IT portal.", web_prompts_by_stage["rewrite_query"][0])
        self.assertIn("Recent conversation history:", web_prompts_by_stage["generate_from_web"][0])
        # EvidenceGrade receives history on both grade_kb and grade_web
        for grade_prompt in web_prompts_by_stage["EvidenceGrade"]:
            self.assertIn("Recent conversation history:", grade_prompt)

        # 3. Direct path with history vs empty history
        direct_with_history = FakeLLM(route="direct", answer_text="You're welcome!")
        with patch("app.rag.workflow.llm", return_value=direct_with_history):
            ask("Thanks!", session_id="sess-1", chat_history=history)
        self.assertIn("Recent conversation history:", dict(direct_with_history.prompts)["direct_answer"])

        empty_llm = FakeLLM(route="kb", grades=["good"], answer_text="Single turn.")
        with (
            patch("app.rag.workflow.llm", return_value=empty_llm),
            patch("app.rag.workflow.get_retriever", return_value=kb_retriever),
        ):
            ask("How do I reset VPN?", session_id="sess-2", chat_history=[])
        for _, prompt in empty_llm.prompts:
            self.assertNotIn("Recent conversation history:", prompt)

    def test_stream_ask_kb_path_emits_ordered_steps_and_final_state(self):
        docs = [Document(page_content="Reset via self-service.", metadata={"source": r"data\sample_kb\vpn.md"})]
        fake_llm = FakeLLM(route="kb", grades=["good"], answer_text="Use self-service portal.")
        fake_retriever = FakeRetriever(docs)

        with (
            patch("app.rag.workflow.llm", return_value=fake_llm),
            patch("app.rag.workflow.get_retriever", return_value=fake_retriever),
        ):
            events = list(
                stream_ask(
                    "How do I reset VPN?",
                    session_id="s-kb",
                    chat_history=[{"role": "user", "content": "Hi"}],
                )
            )

        step_events = [e for e in events if e["event"] == "step"]
        final_events = [e for e in events if e["event"] == "final_state"]
        self.assertEqual(len(final_events), 1)
        self.assertEqual(events[-1]["event"], "final_state")

        self.assertEqual(
            [e["data"]["node"] for e in step_events],
            ["route_question", "retrieve_kb", "grade_kb", "generate_from_kb"],
        )
        self.assertEqual([e["data"]["step"] for e in step_events], ["01", "02", "03", "06"])

        prev_len = 0
        for e in step_events:
            data = e["data"]
            self.assertEqual(data["status"], "done")
            self.assertTrue(data["trace_item"])
            self.assertGreater(len(data["trace"]), prev_len)
            self.assertEqual(data["trace"][-1], data["trace_item"])
            prev_len = len(data["trace"])

        final_state = final_events[0]["data"]
        self.assertEqual(final_state["source_used"], "private_kb")
        self.assertEqual(final_state["answer"], "Use self-service portal.")
        self.assertEqual(final_state["session_id"], "s-kb")
        self.assertEqual(final_state["citations"][0]["title"], "vpn.md")
        self.assertEqual(final_state["citations"][0]["snippet"], "Reset via self-service.")
        self.assertEqual(final_state["trace"], step_events[-1]["data"]["trace"])

    def test_stream_ask_insufficient_and_direct_paths(self):
        # Insufficient path with retry
        insuff_llm = FakeLLM(
            route="kb",
            grades=["weak", "weak", "weak", "weak"],
            rewrite_text="refined query",
        )
        insuff_retriever = FakeRetriever([Document(page_content="nope", metadata={"source": "a.md"})])
        insuff_web = FakeWebSearch({"results": [{"title": "X", "url": "https://x.test", "content": "weak"}]})

        with (
            patch("app.rag.workflow.llm", return_value=insuff_llm),
            patch("app.rag.workflow.get_retriever", return_value=insuff_retriever),
            patch("app.rag.workflow.web_search_tool", return_value=insuff_web),
        ):
            events = list(stream_ask("Obscure issue", session_id="s-ins"))

        step_events = [e for e in events if e["event"] == "step"]
        self.assertEqual(
            [e["data"]["node"] for e in step_events],
            [
                "route_question",
                "retrieve_kb",
                "grade_kb",
                "search_web",
                "grade_web",
                "rewrite_query",
                "retrieve_kb",
                "grade_kb",
                "search_web",
                "grade_web",
                "insufficient",
            ],
        )
        self.assertEqual(
            [e["data"]["step"] for e in step_events],
            ["01", "02", "03", "04", "03", "05", "02", "03", "04", "03", "06"],
        )
        for e in step_events[:-1]:
            self.assertEqual(e["data"]["status"], "done")
        self.assertEqual(step_events[-1]["data"]["status"], "warning")

        final_state = events[-1]["data"]
        self.assertEqual(events[-1]["event"], "final_state")
        self.assertEqual(final_state["source_used"], "insufficient_evidence")
        self.assertEqual(final_state["citations"], [])

        # Direct path
        direct_llm = FakeLLM(route="direct", answer_text="Hi there!")
        with patch("app.rag.workflow.llm", return_value=direct_llm):
            direct_events = list(stream_ask("Hello"))
        self.assertEqual(
            [e["data"]["node"] for e in direct_events if e["event"] == "step"],
            ["route_question", "direct_answer"],
        )
        self.assertEqual(
            [e["data"]["step"] for e in direct_events if e["event"] == "step"],
            ["01", "06"],
        )
        self.assertEqual(direct_events[-1]["data"]["source_used"], "direct")

    def test_stream_ask_handles_three_tuple_namespace_chunks(self):
        fake_chunks = [
            ((), "values", {"trace": []}),
            ((), "updates", {"route_question": {"source_used": "direct", "trace": ["Router → DIRECT"]}}),
            ((), "updates", {"direct_answer": {"answer": "Hi", "source_used": "direct", "trace": ["Router → DIRECT", "Direct response → no retrieval"]}}),
            ((), "values", {"answer": "Hi", "source_used": "direct", "trace": ["Router → DIRECT", "Direct response → no retrieval"]}),
        ]
        with patch.object(agent_graph, "stream", return_value=iter(fake_chunks)):
            events = list(stream_ask("Hello"))

        self.assertEqual([e["event"] for e in events], ["step", "step", "final_state"])
        self.assertEqual(events[0]["data"]["node"], "route_question")
        self.assertEqual(events[1]["data"]["node"], "direct_answer")
        self.assertEqual(events[2]["data"]["answer"], "Hi")

    def test_ask_and_stream_ask_tolerate_non_dict_chat_history_entries(self):
        malformed_history = [None, "bad", 123, {"role": "user", "content": "ok"}]

        ask_llm = FakeLLM(route="direct", answer_text="Handled ask.")
        with patch("app.rag.workflow.llm", return_value=ask_llm):
            ask_result = ask("follow up", session_id="s-mal", chat_history=malformed_history)

        self.assertEqual(ask_result["chat_history"], [{"role": "user", "content": "ok"}])
        ask_prompts = dict(ask_llm.prompts)
        self.assertIn("Recent conversation history:\nUser: ok", ask_prompts["RouteDecision"])
        self.assertIn("Recent conversation history:\nUser: ok", ask_prompts["direct_answer"])

        stream_llm = FakeLLM(route="direct", answer_text="Handled stream.")
        with patch("app.rag.workflow.llm", return_value=stream_llm):
            events = list(stream_ask("follow up", session_id="s-mal", chat_history=malformed_history))

        final_state = events[-1]["data"]
        self.assertEqual(events[-1]["event"], "final_state")
        self.assertEqual(final_state["chat_history"], [{"role": "user", "content": "ok"}])
        stream_prompts = dict(stream_llm.prompts)
        self.assertIn("Recent conversation history:\nUser: ok", stream_prompts["RouteDecision"])
        self.assertIn("Recent conversation history:\nUser: ok", stream_prompts["direct_answer"])

    def test_search_web_handles_results_none_and_null_or_whitespace_fields(self):
        null_results_web = FakeWebSearch({"answer": "Summary only", "results": None})
        with patch("app.rag.workflow.web_search_tool", return_value=null_results_web):
            null_res = search_web({"current_query": "vpn", "trace": []})
        self.assertEqual(null_res["citations"], [])
        self.assertEqual(null_res["web_results"], "Search answer: Summary only")

        edge_web = FakeWebSearch(
            {
                "results": [
                    "not-a-dict",
                    {"title": None, "url": "https://d.example", "content": None},
                    {"title": None, "url": None, "content": "body5"},
                    {"title": "   ", "url": "https://f.example", "content": "  trimmed? no  "},
                    {"title": "  \t ", "url": "  ", "content": None},
                ]
            }
        )
        fake_llm = FakeLLM(route="kb", grades=["weak", "good"], answer_text="Web fallback ok.")
        fake_retriever = FakeRetriever([Document(page_content="weak", metadata={"source": "a.md"})])

        with (
            patch("app.rag.workflow.llm", return_value=fake_llm),
            patch("app.rag.workflow.get_retriever", return_value=fake_retriever),
            patch("app.rag.workflow.web_search_tool", return_value=edge_web),
        ):
            result = ask("Check vendor status")

        self.assertEqual(result["source_used"], "web_search")
        self.assertEqual(
            result["citations"],
            [
                {"title": "https://d.example", "url": "https://d.example", "type": "web", "snippet": ""},
                {"title": "Web Result", "url": "", "type": "web", "snippet": "body5"},
                {"title": "https://f.example", "url": "https://f.example", "type": "web", "snippet": "  trimmed? no  "},
                {"title": "Web Result", "url": "", "type": "web", "snippet": ""},
            ],
        )

    def test_grade_kb_and_generate_from_kb_handle_duck_typed_metadata_none(self):
        duck_docs = [
            SimpleNamespace(page_content="Reset MFA at https://id.company.local", metadata=None),
            SimpleNamespace(page_content="Second duck chunk", metadata="invalid"),
        ]
        fake_llm = FakeLLM(route="kb", grades=["good"], answer_text="Duck KB answer.")
        fake_retriever = FakeRetriever(duck_docs)

        with (
            patch("app.rag.workflow.llm", return_value=fake_llm),
            patch("app.rag.workflow.get_retriever", return_value=fake_retriever),
        ):
            result = ask("How do I reset MFA?")

        self.assertEqual(result["source_used"], "private_kb")
        self.assertEqual(result["answer"], "Duck KB answer.")
        self.assertEqual(
            result["citations"],
            [
                {"title": "Private KB", "url": "", "type": "private_kb", "snippet": "Reset MFA at https://id.company.local"},
                {"title": "Private KB", "url": "", "type": "private_kb", "snippet": "Second duck chunk"},
            ],
        )
        prompts = dict(fake_llm.prompts)
        self.assertIn("Source: unknown", prompts["EvidenceGrade"])
        self.assertIn("[Source: unknown]", prompts["generate_from_kb"])

    def test_format_chat_history_filters_before_slicing(self):
        history = [
            {"role": "user", "content": "valid 0"},
            {"role": "assistant", "content": "valid 1"},
            {"role": "user", "content": "valid 2"},
            {"role": "assistant", "content": "valid 3"},
            {"role": "user", "content": "valid 4"},
            {"role": "assistant", "content": "valid 5"},
            None,
            "bad",
            123,
            {"role": "user", "content": ""},
            {"role": "assistant", "content": "   "},
            {"role": "user", "content": None},
            {},
            {"role": "assistant", "content": "\n\t"},
        ]

        formatted_all = _format_chat_history(history, max_messages=8)
        for i in range(6):
            self.assertIn(f"valid {i}", formatted_all)

        formatted_capped = _format_chat_history(history, max_messages=4)
        self.assertNotIn("valid 0", formatted_capped)
        self.assertNotIn("valid 1", formatted_capped)
        self.assertEqual(
            formatted_capped,
            "Recent conversation history:\n"
            "User: valid 2\n"
            "Assistant: valid 3\n"
            "User: valid 4\n"
            "Assistant: valid 5\n\n",
        )


if __name__ == "__main__":
    unittest.main()
