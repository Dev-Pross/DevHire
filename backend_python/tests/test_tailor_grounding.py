"""Run from backend_python:  python -m unittest tests.test_tailor_grounding

No network, database or Redis: the model and Redis are replaced with fakes.
"""
import sys
import types
import unittest
from unittest.mock import patch

from pydantic import create_model


class FakeRedis:
    def __init__(self):
        self.data = {}

    def set(self, k, v, nx=False, ex=None):
        if nx and k in self.data:
            return None
        self.data[k] = v
        return True

    def get(self, k): return self.data.get(k)
    def setex(self, k, ttl, v): self.data[k] = v
    def delete(self, k): self.data.pop(k, None)
    def hgetall(self, k): return {a: str(b) for a, b in self.data.get(k, {}).items()}
    def ttl(self, k): return 1000
    def expire(self, k, s): return True

    def hset(self, k, field=None, value=None, mapping=None):
        self.data.setdefault(k, {}).update(mapping or {field: value})

    def hincrby(self, k, field, n):
        h = self.data.setdefault(k, {})
        h[field] = int(h.get(field, 0)) + n
        return h[field]

    def pipeline(self):
        outer, calls = self, []

        class Pipe:
            def __getattr__(self, name):
                if name == "execute":
                    return lambda: [getattr(outer, n)(*a, **kw) for n, a, kw in calls]
                return lambda *a, **kw: calls.append((name, a, kw))
        return Pipe()


REDIS = FakeRedis()
sys.modules["config"] = types.SimpleNamespace(redis_client=REDIS)

from fastapi import HTTPException  # noqa: E402
from agents import resume_grounding as g  # noqa: E402
from agents import tailor, tailor_chat_agent as chat  # noqa: E402
from agents.tailor_v2_models import ReviseComment, TailorV2GenerateRequest, TailorV2ReviseRequest  # noqa: E402
from main.routes import tailor_v2 as route  # noqa: E402

RESUME = """Asha Rao
Pune, India | asha@example.com
TECHNICAL SKILLS
Languages: Python, TypeScript, SQL
AI & LLM: RAG, LangChain, LangGraph, Embeddings
(Jina), Gemini
Backend: FastAPI, Node.js, Redis, aiohttp
KEY PROJECTS
Shopwise - Price Tracker | Live: https://shopwise.example.com/
Led to 2 job offers and 1 internship by automating price checks end to end.
Built a 5-stage pipeline with aiohttp and Redis queues for nightly crawls.
Added SSE progress streaming with 10-second heartbeats in FastAPI.
Stored prices in SQL tables with hourly refresh jobs.
Quizly - Quiz Maker | Live: https://quizly.example.com/
Built a quiz generator with LangChain; 70+ quizzes made, with 18+ users across 9 countries.
Wrote 25+ REST endpoints in Node.js for quizzes and scores.
EDUCATION
B.Tech, Computer Science - Pune College (May 2025)
"""


def link(): return {"href": "", "text": ""}


def make_format():
    def project(name, *points):
        return {"name": name, "project_line": "x", "href": "https://x.example.com", "points": list(points)}
    return tailor.Format(**{
        "static_profile": {"fullname": "Asha Rao", "location": "Pune", "phone": "1", "email": link(), "linkedin": link(),
                           "github": link(), "portfolio": link(), "education": [], "certifications": []},
        "tailored_jobs": [{
            "job_index": 1, "Role": "Engineer", "professional_summary": "Engineer who builds with Python and FastAPI.",
            "skills": [{"category": "Languages", "values": [{"name": "Python", "level": "Expert", "score": 0.9}]},
                       {"category": "Backend", "values": [{"name": "FastAPI", "level": "Expert", "score": 0.9}]}],
            "projects": [
                project("Shopwise - Price Tracker", "Engineered a 5-stage pipeline with aiohttp and Redis.",
                        "Streamed progress over SSE with 10-second heartbeats.", "Stored prices in SQL with hourly jobs."),
                project("Quizly - Quiz Maker", "Built a LangChain generator for 70+ quizzes across 9 countries.",
                        "Wrote 25+ REST endpoints in Node.js."),
            ],
            "experience": [], "achievements": []}]})


def edit(**fields):
    fields.setdefault("not_in_resume", [])
    return create_model("Edit", **{k: (object, ...) for k in fields})(**fields)


class Grounding(unittest.TestCase):
    def test_invented_claims_are_caught(self):
        section = g.entry_sections(["Shopwise"], RESUME)["Shopwise"]
        for line in ("Delivered the platform to internal recruiting teams, achieving rapid adoption.",
                     "Enabled processing of thousands of price checks per week.",
                     "Real users: data not publicly disclosed.",
                     "Cut crawl costs by 40% with Redis.",
                     "Deployed the crawlers on Kubernetes.",
                     "Stored prices in PostgreInt tables."):
            self.assertTrue(g.unsupported_reasons(line, RESUME, section), line)

    def test_numbers_cannot_move_between_projects(self):
        section = g.entry_sections(["Shopwise", "Quizly"], RESUME)["Shopwise"]
        self.assertEqual(g.unsupported_numbers("Served 18+ users", section), ["18"])

    def test_own_sentences_pass(self):
        for name, section in g.entry_sections(["Shopwise", "Quizly"], RESUME).items():
            sentences = g.entry_sentences(section, RESUME)
            self.assertGreaterEqual(len(sentences), 2)
            for s in sentences:
                self.assertEqual(g.unsupported_reasons(s, RESUME, section), [], s)

    def test_skill_matching(self):
        for yes in ("React / Node.js", "Embeddings (Jina)", "LangGraph", "REST APIs"):
            self.assertTrue(g.is_grounded(yes, RESUME), yes)
        for no in ("Kubernetes", "Java", "C", "R", "Go", "Spring Boot", "React Native", "Azure"):
            self.assertFalse(g.is_grounded(no, RESUME), no)

    def test_dropped_results_come_back_and_bad_content_goes(self):
        fmt = make_format()
        job = fmt.tailored_jobs[0]
        job.projects[1].points.append("Reduced churn by 35% for enterprise customers.")
        job.skills[0].values.append(tailor.SkillValue(name="Kubernetes", level="Expert", score=0.9))
        job.professional_summary += " Cut costs by 60%."
        g.ground_format(fmt, RESUME, ["AI Engineer building LLM agents"], 3)
        text = " ".join(p for proj in job.projects for p in proj.points)
        for wanted in ("2 job offers", "1 internship", "18+ users", "9 countries", "70+"):
            self.assertIn(wanted, text)
        for unwanted in ("35%", "enterprise"):
            self.assertNotIn(unwanted, text)
        self.assertNotIn("60%", job.professional_summary)
        self.assertTrue(all(2 <= len(p.points) <= 3 for p in job.projects))
        names = [v.name for c in job.skills for v in c.values]
        self.assertNotIn("Kubernetes", names)
        self.assertTrue({"RAG", "LangChain", "LangGraph"} <= set(names))

    def test_no_ai_section_forced_on_other_jobs(self):
        fmt = make_format()
        g.ground_format(fmt, RESUME, ["Backend engineer, Java, SQL"], 3)
        self.assertNotIn("AI & LLM", [c.category for c in fmt.tailored_jobs[0].skills])

    def test_bullet_glyph_layout(self):
        text = "PROJECTS\nFoo | 2024\n\u2022 Shipped an app used by 500 users in\nthree cities\n\u2022 Built the API with Flask and tests\nEDUCATION\n"
        section = g.entry_sections(["Foo"], text)["Foo"]
        self.assertEqual(g.entry_sentences(section)[0], "Shipped an app used by 500 users in three cities")


class Revision(unittest.TestCase):
    def run_edit(self, key, instruction, *answers):
        with patch.object(chat.gemini_gateway, "generate", side_effect=list(answers)) as model:
            result = chat.revise_resume(make_format(), RESUME, "AI Engineer",
                                        [ReviseComment(section_key=key, instruction=instruction)])
        self.calls = model.call_count
        return result

    def test_skill_not_in_resume_warns_and_changes_nothing(self):
        same = [tailor.SkillCategorySimple(category="Languages", skills=["Python"]),
                tailor.SkillCategorySimple(category="Backend", skills=["FastAPI", "Kubernetes"])]
        for answer in (edit(skills=same), edit(skills=same[:1], not_in_resume=["Kubernetes"])):
            r = self.run_edit("skills", "add Kubernetes", answer)
            self.assertFalse(r.changed)
            self.assertEqual(len(r.warnings), 1)
            self.assertIn("I don't see Kubernetes in your resume", r.warnings[0])
            self.assertIn("please update your base resume", r.warnings[0])

    def test_mixed_request_adds_real_skill_and_warns_about_the_other(self):
        r = self.run_edit("skills", "add LangGraph and Kubernetes", edit(skills=[]))
        names = [v.name for c in r.format.tailored_jobs[0].skills for v in c.values]
        self.assertTrue(r.changed)
        self.assertIn("LangGraph", names)
        self.assertNotIn("Kubernetes", names)
        self.assertIn("Kubernetes", r.warnings[0])

    def test_adding_skills_never_loses_existing_ones(self):
        only_new = [tailor.SkillCategorySimple(category="AI & LLM", skills=["RAG"])]
        r = self.run_edit("skills", "add RAG", edit(skills=only_new))
        names = [v.name for c in r.format.tailored_jobs[0].skills for v in c.values]
        self.assertTrue({"Python", "FastAPI", "RAG"} <= set(names))

    def test_results_are_added_even_if_the_model_returns_nothing(self):
        r = self.run_edit("projects.0", "add the project results to this project", edit(projects_0=[]))
        self.assertTrue(r.changed)
        self.assertIn("2 job offers", " ".join(r.format.tailored_jobs[0].projects[0].points))

    def test_invented_bullet_is_removed(self):
        fake = "Delivered the platform to internal recruiting teams, achieving rapid adoption."
        points = make_format().tailored_jobs[0].projects[0].points
        r = self.run_edit("projects.0", "add the project results", edit(projects_0=points + [fake]))
        text = " ".join(r.format.tailored_jobs[0].projects[0].points)
        self.assertNotIn("recruiting", text)
        self.assertIn("1 internship", text)

    def test_number_not_in_resume_warns(self):
        points = make_format().tailored_jobs[0].projects[1].points
        r = self.run_edit("projects.1", "add 5000 users", edit(projects_1=points + ["Reached 5000 users."]))
        self.assertFalse(r.changed)
        self.assertIn("5000 users", r.warnings[0])

    def test_removal_still_works(self):
        r = self.run_edit("skills", "remove FastAPI",
                          edit(skills=[tailor.SkillCategorySimple(category="Languages", skills=["Python"])]))
        self.assertEqual([v.name for c in r.format.tailored_jobs[0].skills for v in c.values], ["Python"])

    def test_no_op_retries_once_and_says_so(self):
        points = make_format().tailored_jobs[0].projects[0].points
        r = self.run_edit("projects.0", "make it stronger", edit(projects_0=points), edit(projects_0=points))
        self.assertEqual(self.calls, 2)
        self.assertFalse(r.changed)
        self.assertIn("didn't use a revision", r.message)

    def test_look_alike_hyphen_is_not_a_change(self):
        points = [p.replace("-", "\u2011") for p in make_format().tailored_jobs[0].projects[0].points]
        r = self.run_edit("projects.0", "improve", edit(projects_0=points), edit(projects_0=points))
        self.assertFalse(r.changed)

    def test_edit_cannot_flood_a_project_with_bullets(self):
        many = [f"Wrote REST endpoints in Node.js for quizzes {w}." for w in ("daily", "weekly", "nightly", "safely", "fast")]
        r = self.run_edit("projects.1", "add real users count", edit(projects_1=many))
        points = r.format.tailored_jobs[0].projects[1].points
        self.assertLessEqual(len(points), 4)
        self.assertIn("18+ users", " ".join(points))

    def test_project_name_prefix_is_removed(self):
        r = self.run_edit("projects.0", "add the results",
                          edit(projects_0=["Shopwise - Price Tracker: Led to 2 job offers and 1 internship with Redis."]))
        self.assertEqual(r.format.tailored_jobs[0].projects[0].points[0], "Led to 2 job offers and 1 internship with Redis.")

    def test_model_failure_is_raised(self):
        with self.assertRaises(RuntimeError):
            self.run_edit("summary", "make it shorter", RuntimeError("429"))


class Route(unittest.TestCase):
    URL = "https://files.example.com/a.pdf"

    def setUp(self):
        REDIS.data.clear()
        self.sid = route.save_new_session("u1", "AI Engineer role", self.URL, make_format().model_dump(),
                                          {"resume_text": RESUME})["session_id"]

    def revise(self, key, instruction, *answers):
        with patch.object(chat.gemini_gateway, "generate", side_effect=list(answers)):
            return route.revise_v2_resume(TailorV2ReviseRequest(
                user_id="u1", session_id=self.sid, comments=[ReviseComment(section_key=key, instruction=instruction)]))

    def left(self): return route.get_session(self.sid)["revisions_remaining"]

    def test_unchanged_resume_is_free(self):
        r = self.revise("skills", "add Kubernetes", edit(skills=[]))
        self.assertFalse(r.changed)
        self.assertEqual((r.revisions_remaining, self.left(), r.version), (3, 3, 1))

    def test_changed_resume_costs_one_and_is_saved(self):
        r = self.revise("skills", "add LangChain", edit(skills=[]))
        self.assertTrue(r.changed)
        self.assertEqual((r.revisions_remaining, self.left(), r.version), (2, 2, 2))
        self.assertIn("LangChain", str(route.get_session(self.sid)["tailored_json"]))

    def test_failure_is_free_and_releases_the_lock(self):
        for _ in range(2):  # a stuck lock would turn the second call into 409
            with self.assertRaises(HTTPException) as e:
                self.revise("summary", "make it shorter", RuntimeError("boom"))
            self.assertEqual(e.exception.status_code, 502)
        self.assertEqual(self.left(), 3)

    def test_limit_is_enforced(self):
        REDIS.data[f"tailor_v2:{self.sid}"]["revisions_used"] = 3
        with self.assertRaises(HTTPException) as e:
            self.revise("skills", "add RAG", edit(skills=[]))
        self.assertEqual(e.exception.status_code, 429)

    def test_new_resume_does_not_reuse_the_old_result(self):
        def generate(url):
            with patch.object(route, "tailor_jobs", side_effect=lambda *a, **k: make_format()) as model, \
                 patch.object(route.requests, "get", return_value=types.SimpleNamespace(content=b"")), \
                 patch.object(route, "extract_resume_text_from_bytes", return_value=RESUME):
                out = route.generate_v2_resume(TailorV2GenerateRequest(user_id="u1", job_desc="AI Engineer role", resume_url=url))
            return model.call_count, out
        self.assertEqual(generate(self.URL)[0], 0)
        calls, out = generate("https://files.example.com/b.pdf")
        self.assertEqual(calls, 1)
        self.assertIn("18+ users", str(out.tailored_json))


if __name__ == "__main__":
    unittest.main()
