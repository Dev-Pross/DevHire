"""Runs the Easy Apply agent on a local copy of LinkedIn's page layout. No network, no real applications."""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

import agents.apply_agent as aa
from agents.easy_apply_form import same_school

PAGE = """<!doctype html><body><main>
<button aria-label="Easy Apply to Job" onclick="openForm()">Easy Apply</button><button>Next</button></main>
<div role="dialog" style="position:fixed;top:0;right:0;width:300px;height:40px">
  <input placeholder="Search" data-testid="typeahead-input" componentkey="SearchResults_SearchTyahInputRef"></div>
<div id="host"></div>
<script>
const KIND='%(kind)s', BROKEN=%(broken)s, SILENT=%(silent)s;
window.sent=null; let step=0, data={}, file=null, picked='Old_Saved.pdf', school='%(school)s', root, box;
const F={
 0:()=>`<h3>Contact info</h3><label for=p>Phone*</label><input id=p type=tel required>`,
 1:()=>`<h3>Resume</h3><button id=up type=button>Upload resume</button>
   <div>${[file,'Old_Saved.pdf'].filter(Boolean).map(n=>`<div><label><input type=radio name=cv value="${n}" ${picked==n?'checked':''}>${n}</label></div>`).join('')}</div>`,
 2:()=>`<h3>Education</h3>`+(school?`<div><label for=s>School*</label><input id=s type=text required value="${school}"><button id=del type=button>Delete education</button></div>`:'<p>None</p>'),
 3:()=>`<h3>Additional questions</h3><label for=y>How many years of work experience do you have with Python?*</label><input id=y type=text required><p id=e></p>
   <fieldset><legend>Are you legally authorized to work in India?*</legend><input type=radio id=a1 name=au value=Yes required><label for=a1>Yes</label><input type=radio id=a2 name=au value=No><label for=a2>No</label></fieldset>`,
 4:()=>`<h3>Review your application</h3>`};
function openForm(){
  if(KIND=='shadow'){root=document.getElementById('host').attachShadow({mode:'open'})} else root=document.body;
  box=document.createElement(KIND=='legacy'?'div':'dialog'); if(KIND=='legacy')box.className='artdeco-modal';
  box.setAttribute('aria-labelledby','dialog-header'); root.appendChild(box);
  setTimeout(()=>{draw(); if(box.showModal)box.showModal()},800)}
const q=s=>box.querySelector(s);
function draw(){
  box.innerHTML=`<h2 id=dialog-header>Apply to Acme</h2><progress max=4 value=${step}></progress><form onsubmit="return false">${F[step]()}</form>
   <footer><button id=go type=button>${step==4?'Submit application':step==3?'Review':'Next'}</button></footer>`;
  q('#go').onclick=next;
  if(q('#up'))q('#up').onclick=()=>{const i=document.createElement('input');i.type='file';i.onchange=()=>{file=i.files[0].name;draw()};i.click()};
  box.querySelectorAll('[name=cv]').forEach(r=>r.onchange=()=>picked=r.value);
  if(q('#del'))q('#del').onclick=()=>{school='';window.deleted=true;draw()}}
function next(){
  if(step==0){if(!q('#p').value)return; data.phone=q('#p').value}
  if(step==3){const v=q('#y').value;
    if(BROKEN||!/^\\d+$/.test(v)){q('#e').textContent='Enter a whole number larger than 0';return}
    const r=q('[name=au]:checked'); if(!r)return; data.years=v; data.auth=r.value}
  if(step==4){ if(SILENT)return; window.sent={...data,resume:picked}; box.innerHTML='<h2>Application sent</h2>';return}
  step++; draw()}
</script></body>"""


class EasyApplyForm(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pw = await async_playwright().start()
        self.browser = None
        for opts in ({}, {"channel": "chrome"}, {"channel": "msedge"}):
            try:
                self.browser = await self.pw.chromium.launch(**opts)
                break
            except Exception:
                continue
        if not self.browser:
            await self.pw.stop()
            self.skipTest("no browser available")
        self.page = await self.browser.new_page()
        self.saved_education, aa.MY_EDUCATION = aa.MY_EDUCATION, [{"school": "Anna University"}]

    async def asyncTearDown(self):
        aa.MY_EDUCATION = self.saved_education
        await self.browser.close()
        await self.pw.stop()

    async def apply(self, kind="dialog", broken=False, silent=False, school="Anna University"):
        js = {True: "true", False: "false"}
        await self.page.set_content(PAGE % {"kind": kind, "broken": js[broken], "silent": js[silent], "school": school})
        agent = aa.EasyApplyAgent(self.page, user_profile={"cached_answers": {
            "text::Search": "Wrong", "text::How many years of work experience do you have with Python?*": "2"}})
        agent.reset_for_new_job()
        t = time.time()
        self.assertTrue(await agent.find_and_click_easy_apply())
        ok = await agent.fill_and_submit_modal(
            {"first": "A", "last": "B", "email": "a@example.com", "phone": "9000000000"},
            {"name": "RESUME.pdf", "mimeType": "application/pdf", "buffer": b"%PDF-1.4"})
        self.seconds = time.time() - t
        return ok, agent, await self.page.evaluate("window.sent")

    async def check_sent(self, kind):
        ok, agent, sent = await self.apply(kind)
        self.assertTrue(ok)
        self.assertEqual(sent["resume"], "RESUME.pdf")      # not LinkedIn's saved one
        self.assertEqual(sent["phone"], "9000000000")
        self.assertEqual(sent["auth"], "Yes")
        self.assertTrue(sent["years"].isdigit())
        self.assertIsNone(await self.page.evaluate("window.deleted || null"))   # own school kept
        self.assertEqual(await self.page.locator("[data-testid=typeahead-input]").input_value(), "")
        self.assertLess(self.seconds, 90)

    async def test_native_dialog(self):
        await self.check_sent("dialog")

    async def test_form_in_shadow_root(self):
        await self.check_sent("shadow")

    async def test_older_modal(self):
        await self.check_sent("legacy")

    async def test_rejected_field_stops_early_and_is_named(self):
        ok, agent, sent = await self.apply(broken=True)
        self.assertFalse(ok)
        self.assertIsNone(sent)
        self.assertIn("Python", agent.failure_reason)
        self.assertLess(self.seconds, 120)

    async def test_unconfirmed_submit_is_not_counted(self):
        ok, agent, _ = await self.apply(silent=True)
        self.assertFalse(ok)
        self.assertIn("did not confirm", agent.failure_reason)

    async def test_wrong_school_is_removed(self):
        ok, _, sent = await self.apply(school="Harvard University")
        self.assertTrue(ok)
        self.assertTrue(await self.page.evaluate("window.deleted"))


class Schools(unittest.TestCase):
    def test_same_school(self):
        edu = [{"school": "Delhi University"}]
        self.assertTrue(same_school("delhi university", edu, strict=True))
        self.assertFalse(same_school("Delhi Technological University", edu, strict=True))
        self.assertFalse(same_school("Harvard University", edu))
        self.assertTrue(same_school("Any College", []))           # nothing to judge by
        self.assertFalse(same_school("Any College", [], strict=True))
        self.assertTrue(same_school("MVGR College of Engineering(A)", [{"school": "MVGR College of Engineering, Vizianagaram"}]))
        self.assertTrue(same_school("Indian Institute of Technology Bombay", [{"school": "IITB"}]))


if __name__ == "__main__":
    unittest.main()
