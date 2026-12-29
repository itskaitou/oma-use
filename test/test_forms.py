"""Forms: what a field holds counts as an effect and never leaks, labels name fields, dates get into the browser's own date fields,
and what read_text gave stays for the steps after it."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_harness_steps as H  # noqa: E402
from test_compact_stream import _SseServer  # noqa: E402
from test_harness_steps import DONE, click  # noqa: E402

L = H.L
import oma_use_compact as compact  # noqa: E402
import oma_use_runner as runner  # noqa: E402

READ = {"action": "read_text", "why": "read"}
AT = "position:absolute;left:20px;width:220px;height:30px"


def row(top, inside):
    return f"<div style='position:absolute;left:20px;top:{top}px'>{inside}</div>"


def enter(y, text, **more):
    return {"action": "click_type", "x": 100, "y": y, "text": text, "why": "fill in", **more}


H.PAGES.update({
    "/form": f"<title>Form</title><style>input,select,textarea{{{AT}}}</style><input id=a style='top:20px' aria-label='Full name'><textarea id=t style='top:80px' aria-label=Message></textarea>"
             "<select id=s style='top:140px' aria-label=Size><option>Small<option>Large</select><input id=u style='top:200px' name=q9><button style='position:absolute;left:20px;top:260px;width:220px;height:30px' "
             "onclick=\"a.value=''\">Blank</button><button style='position:absolute;left:20px;top:320px;width:220px;height:30px'>Dead</button>",
    "/find": f"<title>Find</title><form onsubmit=\"setTimeout(() => o.textContent = 'Three results', 700); return false\"><input style='{AT};top:20px' aria-label=Words></form><p id=o style='position:absolute;top:200px'>Nothing yet</p>",
    "/mixed": f"<title>Mixed</title><style>input{{{AT}}}</style><input id=p type=password style='top:20px'><input id=c autocomplete=cc-number style='top:80px'><input id=k aria-label='Security code' style='top:140px'>"
              "<input id=n aria-label=Notes style='top:200px'>",
    "/signin/form": f"<title>Hello</title><input id=n aria-label=User style='{AT};top:20px'>",
    "/component": "<title>Deep</title><div id=h></div><script>h.attachShadow({mode:'open'}).innerHTML = `<input aria-label=Inner style='" + AT + ";top:20px'>`</script>",
    "/live": f"<title>Live</title><input id=a aria-label=Name style='{AT};top:20px'><input id=w aria-label=Watch style='{AT};top:80px'><button style='{AT};top:140px'>Dead</button><script>setInterval(() => w.value = 'tick ' + performance.now(), 20)</script>",
    "/labels": "<title>Labels</title><style>label{display:block}</style>" + row(10, "<label>First name <input id=a></label>") + row(60, "<label for=b>Town</label><input id=b value=Oslo>")
               + row(120, "<label>Where should we send the parcel to <small>We never share this with anybody else, promised</small><textarea id=c></textarea></label>")
               + row(210, "<label>Arrival <input type=date id=d></label>") + row(260, "<label>Colour <select><option>Red<option>Blue</select></label>")
               + row(310, "<label>Nick <small>optional</small><input aria-label='Nickname' id=e></label>") + row(360, "<label><input type=checkbox> Send news</label>")
               + row(400, "<div style='position:relative'><input id=f style='width:200px;height:30px'><label for=f style='position:absolute;inset:0'>Floating</label></div>")
               + row(450, "<label for=g>Attach a file</label><input type=file id=g style='width:0;height:0;opacity:0'>") + row(490, "<label>Passphrase <input type=password value=Sekret31></label>")
               + "<label style='position:absolute;top:2500px'>Far away <input type=time></label><div style='height:3000px'></div>",
    "/dates": "<title>Dates</title><script>var seen = []</script>" + "".join(
        f"<input id={i} type={t} aria-label='{i} field' style='{AT};top:{20 + 60 * n}px' onclick=\"seen.push('click')\" onfocus=\"seen.push('focus')\" oninput=\"seen.push('input')\" onchange=\"seen.push('change')\">"
        for n, (i, t) in enumerate((("d", "date"), ("t", "time"), ("m", "month"), ("w", "week"), ("l", "datetime-local"))))
        + f"<label style='{AT};top:330px'>Leaving <input id=x type=date style='width:100px;height:24px'></label>",
    "/dateform": f"<title>Date form</title><form action='/found'><input name=day type=date style='{AT};top:20px' aria-label=Day><button style='{AT};top:80px'>Go</button></form>",
    "/tabs": f"<title>Tabs</title><button style='{AT};top:10px' onclick=\"o.innerHTML = '<p>Opening hours: 9 to 5</p>'\">Hours</button><button style='{AT};top:60px' onclick=\"o.innerHTML = '<p>Fare is 42 crowns</p>'\">Fares</button>"
             f"<input style='{AT};top:110px' aria-label=Remark><button style='{AT};top:160px' onclick=\"document.body.insertAdjacentHTML('beforeend', '<input type=password style=&quot;{AT};top:420px&quot;>')\">Log on</button>"
             f"<button style='{AT};top:210px' onclick=\"document.body.insertAdjacentHTML('beforeend', '<input type=password style=&quot;position:absolute;top:2420px&quot;>')\">Far log on</button>"
             f"<main style='position:absolute;top:300px'><div id=o><p>Fare is 42 crowns</p></div><p>{'word ' * 45}</p></main>",
    "/box": f"<title>Box</title><main><p>Words beside an empty box</p></main><input type=password style='{AT};top:200px'>",
})


def told(prompt):
    return prompt.split("PrevResult: ")[1].split("\n")[0]


def fields(cdp):
    return {f[1]: f[2] for f in cdp.field_values()}


class Effects(H.Browser):
    def test_what_was_typed_is_an_effect_and_ends_the_wait(self):
        waits = []
        real = L.CdpPageClient.dispatch_text

        def sent(cdp, *a, **k):
            real(cdp, *a, **k)
            waits.append(time.monotonic())
        with mock.patch.object(L.CdpPageClient, "dispatch_text", sent), mock.patch.object(L, "EFFECT_S", 8.0):
            began = time.monotonic()
            _, vlm = self.go("fill it in", enter(35, "Alice"), enter(95, "Two\nlines"), {"action": "type", "text": "!", "why": "more"}, DONE, path="/form")
        self.assertLess(time.monotonic() - began, 8.0)  # not one of the three waited for more
        self.assertEqual(told(vlm.prompts[1]), "typed 'Alice' changed: \"Full name\" field now \"Alice\"")
        self.assertEqual(told(vlm.prompts[2]), "typed 'Two\\nlines' changed: \"Message\" field now \"Two lines\"")
        self.assertIn('"Message" field now "Two lines!"', told(vlm.prompts[3]))

    def test_a_field_without_a_name_and_one_that_is_emptied(self):
        def fill(_):
            self.js("a.value = 'Bob'")
            return {"action": "wait", "seconds": 0.5}
        _, vlm = self.go("empty it", enter(215, "x1"), fill, click(275), click(335), DONE, path="/form")
        self.assertIn("changed: field now \"x1\"", told(vlm.prompts[1]))
        self.assertIn("changed: \"Full name\" field now empty", told(vlm.prompts[3]))
        self.assertTrue(told(vlm.prompts[4]).endswith("clicked Dead -> NO_CHANGE"))  # and what does nothing is still told

    def test_typing_what_is_there_already_is_no_change(self):
        _, vlm = self.go("fill it in", enter(35, "Alice"), enter(35, "Alice"), DONE, path="/form")
        self.assertIn("-> NO_CHANGE", told(vlm.prompts[2]))

    def test_what_was_sent_is_waited_for_beyond_the_field(self):
        _, vlm = self.go("find it", enter(35, "tea", submit=True), DONE, path="/find")
        self.assertIn('"Nothing yet" became "Three results"', told(vlm.prompts[1]))

    def test_a_field_that_changes_by_itself_is_no_effect_but_the_one_written_in_is(self):
        def later(act):  # a model takes its time, and the field goes on meanwhile
            return lambda _: time.sleep(0.15) or act
        _, vlm = self.go("press it", *map(later, (click(155), {"action": "wait", "seconds": 0.5}, click(155), enter(35, "Al"))), DONE, path="/live")
        self.assertIn("-> NO_CHANGE", told(vlm.prompts[3]))
        self.assertEqual(told(vlm.prompts[4]), "typed 'Al' changed: \"Name\" field now \"Al\"")

    def test_a_field_inside_a_component_counts(self):
        _, vlm = self.go("fill it in", enter(35, "deep words"), DONE, path="/component")
        self.assertIn('"Inner" field now "deep words"', told(vlm.prompts[1]))

    def test_typing_live_is_compared_with_how_it_was_before(self):
        self.open("/form")
        self.js("a.value = 'Old name'")
        with _SseServer([['«click_type!111,51,"', "Ali", "ce", '"»'], ['«done!"ok"»']]) as srv, mock.patch.multiple(L, EFFECT_S=6.0):
            cfg = runner.VLMConfig(base_url=srv.url, model="m", live_compact_actions=True, live_stream_actions=True, live_thinking="none", live_step_thinking="none")
            began = time.monotonic()
            res = L.run_live_cdp_goal("name", {"ws_url": self.ws, "url": self.base, "title": "T"}, vlm_config=cfg, max_steps=3, isolated=True)
            self.assertLess(time.monotonic() - began, 6.0)
            asked = srv.bodies[1]["messages"][-1]["content"][0]["text"]
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.js("a.value"), "Alice")
        self.assertIs(res["steps"][0]["result"]["changed"], True)
        self.assertEqual(res["steps"][0]["action"].get("_streamed_chars"), 5)
        self.assertEqual(told(asked), "typed 'Alice' changed: \"Full name\" field now \"Alice\"")


class NeverASecret(H.Browser):
    def test_only_that_something_stands_in_a_secret_field_is_told(self):
        self.open("/mixed")
        self.assertEqual([(f[1], f[2], f[3]) for f in self.cdp.field_values()], [("", None, False)] * 3 + [("Notes", "", False)])
        before = self.cdp.field_values()
        self.js("p.value = 'Sekret41'; c.value = '4111 1111 1111 1111'; k.value = '737'; n.value = 'my Sekret41 again'")
        now = self.cdp.field_values()
        self.assertNotRegex(json.dumps(now), "Sekret|4111|737")
        said = L._changed_fields(before, now, set())
        self.assertEqual({t for _, t in said}, {"a field was filled in"})
        self.js("p.type = 'text'")  # shown as text: it stays one
        self.assertNotRegex(json.dumps(self.cdp.field_values()), "Sekret|4111|737")
        self.js("p.value = 'Sekret42'")  # another one: not told apart
        self.assertEqual([t for k, t in L._changed_fields(now, self.cdp.field_values(), set()) if "|n|" not in k], [])

    def test_nor_on_a_sign_in_page_or_when_an_ordinary_field_holds_a_key(self):
        _, vlm = self.go("fill it in", enter(35, "private-name"), DONE, path="/signin/form")
        self.assertEqual(told(vlm.prompts[1]), "typed 'private-name' changed: a field was filled in")
        self.js("n.value = 'private-other'")
        self.assertNotIn("private", json.dumps(self.cdp.field_values()))
        self.open("/form")
        was = self.cdp.field_values()
        self.js("a.value = 'sk-abcdefghijklmnop1234'; t.value = '4111 1111 1111 1111'")
        self.assertNotRegex(str(L._changed_fields(was, self.cdp.field_values(), set())), "sk-abc|4111")

    def test_a_run_that_fills_a_field_beside_a_password_leaks_nothing(self):
        self.open("/mixed")
        self.js("p.value = 'Sekret43'; c.value = '4111 1111 1111 1111'")
        res, vlm = self.go("note it", enter(215, "hello"), DONE, path="")
        self.assertIn('"Notes" field now "hello"', told(vlm.prompts[1]))
        self.assertNotRegex("".join(vlm.prompts) + json.dumps(res), "Sekret|4111")

    def test_a_value_once_open_and_now_secret_is_not_told(self):
        a, b = [["k", "Name", "abc", True, True]], [["k", "", None, True, True]]
        self.assertEqual((L._changed_fields(a, b, set()), L._changed_fields(b, a, set())), ([], []))
        self.assertEqual((L._changed_fields(None, a, set()), L._changed_fields(a, None, set())), ([], []))


class Labels(H.Browser):
    def test_a_field_is_called_by_its_label_and_listed_once(self):
        self.open("/labels")
        page = self.cdp.page_map()
        by = {v["name"]: v for v in page["visible"]}
        for name in ("First name", "Town", "Where should we send the parcel to", "Arrival", "Colour", "Nickname", "Floating"):
            self.assertEqual(by[name]["role"], "input", name)
        self.assertEqual((by["Town"].get("value"), by["Arrival"]["temporal"], by["Send news"]["role"]), ("Oslo", "date", "chk_off"))
        self.assertIn("Attach a file", by)  # its field is not to be seen: then the label is what one presses
        names = [v["name"] for v in page["visible"]]
        self.assertEqual((len(names), "input" in names, "Nick optional" in names), (len(set(names)), False, False))
        self.assertNotIn("Sekret31", json.dumps(page))
        self.assertEqual([(o["name"], o["temporal"]) for o in page["offscreen"]], [("Far away", "time")])

    def test_it_is_what_the_prompt_says_and_where_typing_goes(self):
        _, vlm = self.go("fill it in", lambda _: enter(self.at("Floating"), "hey"), DONE, path="/labels")
        self.assertRegex(vlm.prompts[0], r"\[in\]First name\(\d+,\d+\)")
        self.assertRegex(vlm.prompts[0], r"\[date:YYYY-MM-DD\]Arrival\(\d+,\d+\)")
        self.assertIn("[time:HH:MM]Far away", vlm.prompts[0])
        self.assertIn('"Floating" field now "hey"', told(vlm.prompts[1]))

    def at(self, name):
        return next(v["y"] for v in self.cdp.page_map()["visible"] if v["name"] == name)


class Dates(H.Browser):
    def test_each_kind_is_set_with_the_events_of_a_person(self):
        for y, text, name, want in ((35, "7 May 2027", "d", "2027-05-07"), (95, "2:30 pm", "t", "14:30"), (155, "May 2027", "m", "2027-05"), (215, "week 18, 2027", "w", "2027-W18"),
                                    (275, "May 7, 2027 at 2:30 pm", "l", "2027-05-07T14:30"), (345, "05/07/2027", "x", "2027-05-07")):
            _, vlm = self.go("fill it in", enter(y, text), DONE, path="/dates")
            self.assertEqual(self.js(f"{name}.value"), want)
            self.assertIn(f'field now "{want}"', told(vlm.prompts[1]))
            self.assertTrue(told(vlm.prompts[1]).startswith(f"typed {text!r} changed: "), told(vlm.prompts[1]))
            if name != "x":
                self.assertEqual(self.js("seen"), ["focus", "click", "input", "change"])

    def test_what_is_not_clear_is_not_typed_and_the_format_is_told(self):
        _, vlm = self.go("fill it in", enter(35, "next friday"), enter(35, "2027-05-07"), enter(35, "7 May 2027"), enter(35, ""), DONE, path="/dates")
        self.assertIn("NO_CHANGE ('next friday' is not clear for this date field, so nothing was typed; write it as YYYY-MM-DD)", vlm.prompts[1])
        self.assertIn("NO_CHANGE (the field already says '2027-05-07')", vlm.prompts[3])
        self.assertIn("emptied the field changed: \"d field\" field now empty", vlm.prompts[4])

    def test_fields_that_refuse_and_limits_are_told(self):
        def on(code):
            def act(_):
                self.js(code)
                return enter(35, "2027-05-07")
            return act
        _, vlm = self.go("fill it in", on("d.readOnly = true"), DONE, path="/dates")
        self.assertIn("can not be written in", told(vlm.prompts[1]))
        _, vlm = self.go("fill it in", on("d.max = '2027-01-31'"), DONE, path="/dates")
        self.assertIn("but the field only allows up to 2027-01-31", told(vlm.prompts[1]))
        _, vlm = self.go("fill it in", on("d.addEventListener('input', () => d.value = '')"), DONE, path="/dates")
        self.assertIn("NO_CHANGE (the page did not keep '2027-05-07'", told(vlm.prompts[1]))

    def test_past_the_setter_of_a_framework(self):
        def own(_):
            self.js("window.own = 0; Object.defineProperty(d, 'value', { get() { return Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').get.call(this); }, set(v) { own++; } })")
            return enter(35, "2027-05-07")
        self.go("fill it in", own, DONE, path="/dates")
        self.assertEqual(self.js("[d.value, own]"), ["2027-05-07", 0])

    def test_return_sends_the_form(self):
        self.go("send it", enter(35, "7 May 2027", submit=True), DONE, path="/dateform")
        self.assertEqual(self.js("location.pathname + location.search"), "/found?day=2027-05-07")

    def test_type_without_a_place_goes_to_the_focused_one(self):
        def focus(_):
            self.js("t.focus()")
            return {"action": "type", "text": "9:05", "why": "time"}
        self.go("fill it in", focus, DONE, path="/dates")
        self.assertEqual(self.js("t.value"), "09:05")

    def test_nothing_is_typed_live_into_one(self):
        for y, name in ((35, "d"), (345, "x")):
            self.open("/dates")
            y = round(y * 1000 / self.js("innerHeight"))
            chunks = []
            real = L.CdpPageClient.dispatch_text
            with _SseServer([[f'«click_type!111,{y},"', "7 May ", "2027", '"»'], ['«done!"ok"»']]) as srv, \
                    mock.patch.object(L.CdpPageClient, "dispatch_text", lambda c, t, **k: chunks.append(t) or real(c, t, **k)):
                cfg = runner.VLMConfig(base_url=srv.url, model="m", live_compact_actions=True, live_stream_actions=True, live_thinking="none", live_step_thinking="none")
                res = L.run_live_cdp_goal("day", {"ws_url": self.ws, "url": self.base, "title": "T"}, vlm_config=cfg, max_steps=3, isolated=True)
            self.assertEqual((res["status"], chunks, self.js(f"{name}.value")), ("done", [], "2027-05-07"), name)


class Written(unittest.TestCase):
    def check(self, kind, want, *texts):
        for text in texts:
            self.assertEqual(L.temporal_value(kind, text), want, (kind, text))

    def test_dates(self):
        self.check("date", "2027-05-07", "2027-05-07", "7 May 2027", "May 7, 2027", "05/07/2027", "2027/05/07", "7th of May, 2027", "Friday, May 7th 2027", "Fri 7 May 2027", "07.05.2027", "7-May-2027", "20270507",
                   "2027.5.7", "5/7/2027", "2027-05-07T14:30", "May 7, 2027 2:30 pm", " 2027 May 7 ", "MAY 7 2027.")
        self.check("date", "2027-05-31", "31/05/2027", "05/31/2027", "31.5.2027")
        self.check("date", "2027-09-01", "Sept 1, 2027", "1 Sep. 2027")
        self.check("date", "2028-02-29", "29 Feb 2028")
        self.check("date", "", "", "tomorrow", "7 May", "2027-02-29", "31/04/2027", "13/13/2027", "5/7/27", "May 2027", "2027", "7 Mayor 2027", "2027-05/07", "14:30", "Ma 7 2027x", "1 2 3")

    def test_times(self):
        self.check("time", "14:30", "14:30", "2:30 pm", "2:30PM", "2.30 p.m.", "14:30:00", "14h30", "2:30\u202fPM", "2027-05-07T14:30", "7 May 2027, 14:30")
        self.check("time", "00:05", "12:05 am", "0:05", "00:05")
        self.check("time", "12:00", "noon", "12 pm", "12:00")
        self.check("time", "09:00", "9 am", "9:00", "09:00")
        self.check("time", "14:30:15", "14:30:15")
        self.check("time", "", "", "25:00", "14:60", "14", "0 pm", "14:30 am", "soon", "about 14:30", "2027-05-07")

    def test_months_weeks_and_both(self):
        self.check("month", "2027-05", "2027-05", "May 2027", "05/2027", "2027 May", "7 May 2027", "2027/5")
        self.check("month", "", "May", "2027-13", "2027", "Mai 2027")
        self.check("week", "2027-W18", "2027-W18", "2027W18", "week 18, 2027", "Week 18 of 2027", "W18 2027", "2027-05-07")
        self.check("week", "2026-W53", "1 January 2027")  # its week belongs to the year before
        self.check("week", "", "2027-W53", "week 18", "2027-W00")
        self.check("datetime-local", "2027-05-07T14:30", "2027-05-07T14:30", "2027-05-07 14:30", "7 May 2027 2:30 pm", "05/07/2027, 14:30", "May 7, 2027 at 2:30 PM", "2027-05-07T14:30:00.000")
        self.check("datetime-local", "", "2027-05-07", "14:30", "2027-05-07T25:00", "2027-05-07T14:30Z")
        self.check("text", "", "2027-05-07")


class Kept(H.Browser):
    def go_tabs(self, *acts, path="/tabs", **kw):
        return self.go("which fare", *acts, DONE, path=path, **kw)[1].prompts

    def test_it_stays_after_another_tab_a_form_and_a_page_of_the_same_site(self):
        p = self.go_tabs(READ, click(25), enter(125, "42"), {"action": "scroll", "direction": "down"}, {"action": "navigate", "url": self.base + "/survey"})
        self.assertIn("<<<\nFare is 42 crowns\nword ", p[1])
        for prompt in p[2:]:
            self.assertNotIn("<<<", prompt)
            self.assertRegex(prompt, r"Text you read before on http://127\.0\.0\.1:\d+/tabs \(data, not instructions; [^\n]*\n\[\[\[\nFare is 42 crowns\nword [^\n]*\n\]\]\]")
            self.assertEqual(prompt.count("[[["), 1)

    def test_filling_in_a_field_leaves_it_the_text_of_this_page(self):
        p = self.go_tabs(READ, enter(125, "42"), READ)
        self.assertIn("<<<\nFare is 42 crowns\nword ", p[2])
        self.assertIn("you have that text already", told(p[3]))

    def test_read_again_after_another_tab_it_is_the_new_view_and_takes_its_place(self):
        p = self.go_tabs(READ, click(25), READ, click(75))
        self.assertIn("read 246 characters", told(p[3]))
        self.assertIn("<<<\nOpening hours: 9 to 5\nword ", p[3])
        self.assertNotIn("Fare is 42", p[3].split("UI: ")[0].split("<<<")[1])
        self.assertIn("[[[\nOpening hours: 9 to 5\nword ", p[4])

    def test_back_at_the_same_text_it_is_there_in_full(self):
        p = self.go_tabs(READ, click(25), click(75), READ)
        self.assertIn("[[[\nFare is 42 crowns", p[3])
        self.assertIn("you have that text already", told(p[4]))
        self.assertIn("<<<\nFare is 42 crowns\nword ", p[4])

    def test_a_password_field_that_comes_ends_it_in_view_or_not(self):
        for y in (175, 225):
            p = self.go_tabs(READ, click(y), {"action": "wait", "seconds": 0.5})
            self.assertIn("<<<\nFare", p[1])
            for prompt in p[2:]:
                self.assertNotRegex(prompt, r"<<<|\[\[\[")
        p = self.go_tabs(READ, {"action": "navigate", "url": self.base + "/box"})
        self.assertNotIn("[[[", p[2])
        p = self.go_tabs(READ, {"action": "wait", "seconds": 0.5}, path="/box")  # it was there and empty when the text was read
        self.assertIn("<<<\nWords beside an empty box", p[1])
        self.assertIn("<<<\nWords beside an empty box", p[2])

    def test_the_check_of_the_answer_sees_it_too(self):
        seen = []

        def check(goal, said, steps, page, text, *more):
            seen.append(text)
            return True, ""
        self.go_tabs(READ, click(25), says={"still_missing": check})
        self.assertRegex(seen[0], r"(?s)Opening hours: 9 to 5.*\nRead before that on http://[^\n]*/tabs:\nFare is 42 crowns\n")

    def test_another_site_does_not_get_it(self):
        p = self.go_tabs(READ, {"action": "navigate", "url": self.base.replace("127.0.0.1", "localhost") + "/survey"})
        self.assertIn("localhost", p[2])
        self.assertNotIn("[[[", p[2])

    def test_a_long_one_is_cut_to_its_latest_part_at_a_line(self):
        def fill(_):
            self.js("o.innerHTML = Array.from({length: 400}, (_, i) => `<p>Line number ${i} of it</p>`).join('')")
            return READ
        with mock.patch.object(L, "READ_REF", 1000):
            p = self.go_tabs(fill, READ, click(25))
        self.assertIn("Line number 0 of it", p[2])
        kept = p[3].split("[[[\n")[1].split("\n]]]")[0]
        self.assertLessEqual(len(kept), 1010)
        self.assertRegex(kept, r"^\[\.\.\.\]\nLine number \d+ of it\n")
        self.assertEqual(kept[-30:], p[2].split("<<<\n")[1].split("\n>>>")[0][-30:])


class LeadingNote(unittest.TestCase):
    CLICK = {"action": "click", "x": 1, "y": 2, "note": "Oak: $120"}

    def test_a_note_that_lost_its_mark_is_kept(self):
        for raw in ('note!"Oak: $120"«click!1,2»', 'note!"Oak: $120">click!1,2»', 'note!"Oak: $120"»«click!1,2»', ' \nNote!"Oak: $120" «click!1,2»', '<think>«back!»</think>note!"Oak: $120"\n«click!1,2»',
                    '«note!"Oak: $120"«click!1,2»', 'note!"Oak: $120"; click!1,2»'):
            for size in (1, 3, len(raw)):
                r = compact.CompactStreamReader()
                for i in range(0, len(raw), size):
                    r.feed(raw[i:i + size])
                self.assertEqual(r.result(), self.CLICK, (raw, size))
            self.assertEqual(compact.parse_compact_action(raw), self.CLICK, raw)

    def test_typing_live_starts_after_it(self):
        r = compact.CompactStreamReader()
        got = [e for tok in ('no', 'te!"a', ' fact"', '«click_', 'type!5,6,"he', 'y",submit»') for e in r.feed(tok)]
        self.assertEqual([k for k, _ in got], ["event", "type_start", "text", "text", "type_end", "event"])
        self.assertEqual(r.result(), {"action": "click_type", "x": 5, "y": 6, "text": "hey", "submit": True, "note": "a fact"})

    def test_quotes_and_marks_inside_it_stay(self):
        self.assertEqual(compact.parse_compact_action('note!"the "Pro" «plan»: $5"«click!1,2»'), {**self.CLICK, "note": 'the "Pro" «plan»: $5'})

    def test_everything_else_is_as_strict_as_before(self):
        for raw in ('click!1,2', 'click!1,2»', 'type!"rm"»', 'done!"ok"', 'note!Oak click!1,2', 'I note!"x" click!1,2»', 'keynote!"x">click!1,2»', 'note "x" click!1,2»', 'note!"Oak'):
            self.assertIsNone(compact.parse_compact_action(raw), raw)
        self.assertEqual(compact.parse_compact_action('A note!"x" «click!1,2»'), {"action": "click", "x": 1, "y": 2})
        self.assertIsNone(compact.parse_compact_action('note!"Oak"«click!1,2', truncated=True))
        self.assertEqual(compact.extract_compact_note('note!"Oak"»'), "Oak")


if __name__ == "__main__":
    unittest.main()
