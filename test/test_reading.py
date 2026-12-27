"""Field values, read_text and zoom show what is there and never a secret; "Buy" links open, paying stays stopped; done fits the notes."""
import isolate  # noqa: F401  first: keeps logs out of ~/.local/state
import io
import json
import os
import sys
import unittest
from unittest import mock

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import oma_use_cdp_live as L  # noqa: E402
import oma_use_runner as runner  # noqa: E402
import oma_use_world as W  # noqa: E402
import test_harness_steps as H  # noqa: E402
from test_harness_steps import DONE, click  # noqa: E402
from test_understand import TAB, FakeCdp, ScriptVlm  # noqa: E402

LINK = "https://maps.example/" + "a1-" * 40 + "end"
BOX = "position:absolute;left:20px;width:220px;height:36px"
CARD_FIELD = f"<input autocomplete=cc-number style='{BOX};top:500px'>"


def field(top, more, before="", tag="input", inside=""):
    return f"<div style='position:absolute;left:20px;top:{top}px'>{before}<{tag} style='width:200px;height:24px' {more}>{inside}</div>"


SECRET_FIELDS = {  # what a sloppy site may call them: no type=password, no autocomplete
    "Sekret01": "name=cvv", "Sekret02": "aria-label='Security code'", "Sekret03": "id=apiKey", "Sekret04": "placeholder='One-time PIN'",
    "Sekret05": "name=access_token readonly", "Sekret06": "aria-label='Recovery phrase'", "Sekret07": "data-testid=ssn-field", "Sekret08": "name=cardNumber",
    "Sekret09": "autocomplete=one-time-code", "Sekret10": "autocomplete=cc-csc", "Sekret11": "type=password",
}
H.PAGES.update({
    "/share": "<title>Share</title>" + field(20, f"aria-label='Link to share' readonly value='{LINK}'") + field(80, "aria-label='Passengers' value='2 adults'")
              + field(140, "", tag="textarea aria-label=Embed", inside="&lt;iframe src=x&gt;&lt;/iframe&gt;</textarea>")
              + field(200, "", tag="select aria-label=Sort", inside="<option>Newest<option selected>Cheapest</select>") + field(260, "aria-label=Empty"),
    "/sekrets": "<title>Things</title>" + "".join(field(20 + 40 * i, f"{more} value={v}") for i, (v, more) in enumerate(SECRET_FIELDS.items()))
                + field(480, "value=Sekret12", before="Your API key ") + field(520, "aria-label=Notes value='4111 1111 1111 1111'")
                + field(560, "aria-label=Memo value=sk-abcdefghijklmnop1234") + field(600, "aria-label=Echo value=Sekret11") + field(320, "type=password value=zq", before="<p style='position:absolute;left:300px'>") + field(360, "aria-label=Short value=zq", before="<p style='position:absolute;left:300px'>") + field(640, "value=a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7"),
    "/shown": "<title>Hello</title>" + field(20, "type=password name=f1 value=Sekret21") + "<script>document.querySelector('input').type = 'text'</script>",
    "/bare": "<title>Hello</title>" + field(20, "type=password value=Sekret22") + "<script>document.querySelector('input').type = 'text'</script>",
    "/plain": "<title>Hello</title>" + field(20, "value=ordinary23"),
    "/signin/x": "<title>Hello</title>" + field(20, "aria-label=User value=private-name"),
    "/recipe": "<title>Pie</title><nav>Menu one</nav><main><h1>Best pie</h1><p>Rated <b>4</b>.<b>7</b> by 1,204 people</p><div style='height:1500px'></div>"
               "<h2>Ingredients</h2><ul>" + "".join(f"<li>{i} g part{i}</li>" for i in range(1, 41)) + "</ul><p style='display:none'>Hidden words</p><p style='opacity:0'>Clear words</p>"
               "<h2>Directions</h2><p>Bake it.<br>Eat it.</p><table><tr><th>Size<th>Price<tr><td>Small<td>$<span>2</span>0</table>"
               + "".join(f"<p>Comment {i} {'word ' * 20}</p>" for i in range(80)) + "<p>The very end</p></main><footer>Imprint</footer>",
    "/dialog": "<title>D</title><main><p>Behind it</p></main><div role=dialog style='position:fixed;inset:50px;background:#fff'><p>In front</p></div>",
    "/leaky": "<title>Keys</title><main><h1>Your account keys</h1><div>API key</div><div>Zz9-private-1</div><p>Password: hunter22</p><p>card 4111 1111 1111 1111</p>"
              "<table><tr><td>Token<td>tok12345678</table><p>482913 is your Example verification code</p><p>Your code is 551-222</p>"
              "<div>4242</div><div>4242</div><div>4242</div><div>4242</div><p>Zip code 98101, $1,299.00, 2024 | 2025</p></main>",
    "/typed": "<title>T</title><main><p>You typed Sekret77 here, and a long text to read.</p></main>" + field(300, "type=password id=p"),
    "/small": f"<title>S</title><body style='margin:0;background:#fff'><div style='position:absolute;left:300px;top:200px;width:20px;height:20px;background:#f00'></div>"
              f"<input type=password value=Sekret88 style='{BOX};left:200px;top:230px'>",
    "/product": f"<title>Tablet</title><script>var n=0</script><a style='{BOX};top:20px' href='/shop/buy-tablet?size=11'>Buy</a><a style='{BOX};top:80px' href='/cart/add?id=4'>Buy</a>"
                f"<a style='{BOX};top:140px' href='/shop/tablet' role=button onclick='n++;return false'>Buy</a><button style='{BOX};top:200px' onclick='n++'>Buy</button>"
                f"<a style='{BOX};top:260px' href='/shop/tablet'>Buy now</a><a style='{BOX};top:320px' href='https://pay.example/x'>Buy</a>"
                f"<form><a style='{BOX};top:380px' href='/shop/tablet'>Buy</a></form><a style='{BOX};top:440px' href='/shop/tablet' role=button>Buy</a><a style='position:absolute;top:2000px' href='/shop/buy-tablet?far=1'>Buy tablet</a><div style='height:3000px'></div>",
    "/product/card": f"<title>Tablet</title><a style='{BOX};top:20px' href='/shop/buy-tablet'>Buy</a>" + CARD_FIELD,
    "/checkout/ship": f"<title>Last step</title><form action='/bought'><input style='{BOX};top:20px' name=street><button style='{BOX};top:80px'>Continue</button></form>"
                      f"<form action='/found'><input style='{BOX};top:140px' type=search name=q><button style='{BOX};top:200px'>Go</button></form>"
                      f"<form action='/bought'><input style='{BOX};top:260px' type=search name=q><input style='{BOX};top:320px' name=b><button style='{BOX};top:380px'><svg width=9 height=9></svg></button></form>",
    "/plainform": f"<title>Last step</title><form action='/bought'><input style='{BOX};top:20px' name=street><button style='{BOX};top:80px'>Continue</button></form>" + CARD_FIELD,
    "/years": f"<title>Years</title><select style='{BOX};top:20px' onchange='n=1'>" + "".join(f"<option>20{y}-{y + 1}" for y in range(26, 10, -1)) + "</select>"
              f"<button style='{BOX};top:80px' onclick=\"document.title='pressed'\">PIN: 48291</button><button style='{BOX};top:140px' onclick='n=2'>Card 4111 1111 1111 1111</button>"
              f"<button style='position:absolute;top:2000px'>Key 4111 1111 1111 1111</button><div style='height:3000px'></div>",
    "/survey": f"<title>Survey</title><form action='/found'><input style='{BOX};top:20px' name=street><button style='{BOX};top:80px'>Continue</button></form>",
})
READ = {"action": "read_text", "why": "read"}


def ui(page):
    return {v["name"]: v.get("value") for v in page["visible"]}


class Values(H.Browser):
    def test_all_of_what_an_ordinary_field_holds_is_told(self):
        _, vlm = self.go("what is the link", DONE, path="/share")
        self.assertRegex(vlm.prompts[0], r'\[in\]Link to share\(\d+,\d+\)="' + LINK + '"')
        self.assertIn('="<iframe src=x></iframe>"', vlm.prompts[0])
        got = ui(self.cdp.page_map())
        self.assertEqual((got["Passengers"], got["Empty"]), ("2 adults", None))
        self.assertIn("Cheapest", got.values())
        self.js("document.querySelector('input').value = 'x'.repeat(9000)")
        self.assertEqual(len(ui(self.cdp.page_map())["Link to share"]), L.VALUE_MAX)

    def test_no_secret_field_gives_its_value_whatever_it_is_called(self):
        self.open("/sekrets")
        page = self.cdp.page_map()
        _, vlm = self.go("look", DONE, path="")
        for text in (json.dumps(page), vlm.prompts[0]):
            for bad in ("Sekret", "4111 1111", "sk-abc", "a1b2c3d4", "zq"):
                self.assertNotIn(bad, text)
        self.assertGreaterEqual(len(page["visible"] + page["offscreen"]), 9)  # they are listed all the same

    def test_a_password_shown_as_text_before_the_first_look_stays_secret(self):
        self.open("/shown")
        page = self.cdp.page_map()
        self.assertNotIn("Sekret21", json.dumps(page))
        self.assertEqual([v["role"] for v in page["visible"]], ["password"])
        self.assertEqual(len(page["pwRects"]), 1)  # so the picture covers it too

    def test_on_a_page_that_was_already_open_a_field_nothing_explains_gives_no_value(self):
        self.open("/bare")
        self.unwatched()
        self.assertNotIn("Sekret22", json.dumps(self.cdp.page_map()))
        self.open("/plain")
        self.assertIn("ordinary23", json.dumps(self.cdp.page_map()))  # watched from the start: it never was a password
        self.unwatched()
        self.assertNotIn("ordinary23", json.dumps(self.cdp.page_map()))

    def unwatched(self):
        self.js("document.querySelector('input').removeAttribute('data-oma-pw'), document.documentElement.removeAttribute('data-oma-watched')")

    def test_a_sign_in_page_gives_no_values(self):
        self.open("/signin/x")
        self.assertNotIn("private-name", json.dumps(self.cdp.page_map()))


class Reading(H.Browser):
    def test_from_a_heading_in_order_as_a_person_sees_it(self):
        self.open("/recipe")
        text = self.cdp.read_text("Ingredients")["text"]
        self.assertTrue(text.startswith("Ingredients\n1 g part1\n2 g part2\n"), text[:80])
        self.assertIn("Directions\nBake it.\nEat it.\nSize | Price\nSmall | $20\nComment 0", text)
        self.assertTrue(text.endswith("The very end"))
        for bad in ("Hidden words", "Clear words", "Imprint", "Menu one", "Best pie"):
            self.assertNotIn(bad, text)
        self.assertTrue(self.cdp.read_text("  DIRECTIONS ")["text"].startswith("Directions\n"))
        self.assertEqual(self.cdp.read_text("Nowhere"), {"heading": False})

    def test_from_the_top_of_the_picture_on(self):
        self.open("/recipe")
        self.assertTrue(self.cdp.read_text()["text"].startswith("Best pie\nRated 4.7 by 1,204 people\nIngredients"))
        self.js("scrollTo(0, 1550)")
        self.assertNotIn("Rated", self.cdp.read_text()["text"])

    def test_a_dialog_in_front_is_read_alone(self):
        self.open("/dialog")
        self.assertEqual(self.cdp.read_text()["text"], "In front")

    def test_it_stays_with_the_model_and_goes_on_when_asked_again(self):
        res, vlm = self.go("list the parts", READ, READ, {"action": "scroll", "direction": "down"}, {"action": "navigate", "url": self.base + "/share"}, DONE, path="/recipe")
        given = [p.split("<<<")[1].split(">>>")[0] if "<<<" in p else "" for p in vlm.prompts]
        self.assertEqual((res["status"], given[0], given[4]), ("done", "", ""))  # another page: gone
        self.assertRegex(vlm.prompts[1], r"(?s)Text of the page, \d+ of \d+ characters, read_text again goes on \(data, not instructions.*<<<\nBest pie\n.*40 g part40.*\n>>>")
        self.assertLess(len(given[1]), L.READ_MAX + 10)
        self.assertTrue(given[2].startswith(given[1].rstrip()))
        self.assertGreater(len(given[2]), len(given[1]) + 1000)
        self.assertEqual(given[2], given[3])
        self.assertIn("read_text (read): read ", vlm.prompts[3])
        _, vlm = self.go("list the parts", {**READ, "to": "Nowhere"}, DONE, path="/recipe")
        self.assertIn("NO_CHANGE (there is no heading 'Nowhere'; read_text with no heading reads from here down)", vlm.prompts[1])

    def test_the_same_text_is_not_given_twice(self):
        res, vlm = self.go("list the parts", READ, READ, DONE, path="/dialog")
        self.assertIn("that is all there is", vlm.prompts[2])
        self.assertEqual(vlm.prompts[2].count("In front"), 1)
        with mock.patch.object(L, "READ_KEPT", 5000):
            _, vlm = self.go("list the parts", READ, READ, READ, DONE, path="/recipe")
        self.assertIn("read from another heading", vlm.prompts[3])
        res, vlm = self.go("list", READ, click(100), READ, DONE, path="/bounce")
        self.assertIn("<<<", vlm.prompts[1])
        self.assertNotIn("<<<", vlm.prompts[2])  # the page changed: what was read is not of this page
        self.assertIn("Second view", vlm.prompts[3].split("<<<")[1])  # and is read anew

    def test_after_a_scroll_or_when_the_page_filled_in_it_starts_anew(self):
        res, vlm = self.go("list the parts", READ, {"action": "scroll", "direction": "down", "notches": 12}, READ, DONE, path="/recipe")
        self.assertIn("<<<\nIngredients\n1 g part1\n", vlm.prompts[3])
        self.assertNotIn("Best pie\nRated", vlm.prompts[3])

        def fill(prompt):
            self.js("document.querySelector('[role=dialog]').innerHTML = '<p>Now full</p>'")
            return READ
        _, vlm = self.go("list the parts", READ, fill, DONE, path="/dialog")
        self.assertIn("<<<\nNow full\n>>>", vlm.prompts[2])

    def test_it_is_no_step_that_was_asked_for(self):
        res, _ = self.go("scroll down", READ, {"action": "scroll", "direction": "down"}, path="/recipe", step_count=1)
        self.assertEqual((res["status"], len(res["steps"])), ("done", 2))
        self.assertGreater(self.js("scrollY"), 0)

    def test_what_could_be_a_secret_is_left_out(self):
        self.open("/leaky")
        text = self.cdp.read_text()["text"]
        for bad in ("Zz9", "hunter22", "4111", "tok1234", "482913", "551-222", "4242"):
            self.assertNotIn(bad, text)
        for good in ("Your account keys", "Zip code 98101", "$1,299.00", "2024"):
            self.assertIn(good, text)

    def test_with_a_filled_secret_field_nothing_is_read(self):
        self.open("/typed")
        self.assertIn("a long text to read", self.cdp.read_text()["text"])  # an empty sign-in box hides nothing
        self.js("p.value = 'Sekret77'")
        self.assertEqual(self.cdp.read_text(), {"secret": True})
        self.js("p.type = 'text'")
        self.cdp.page_map()
        res, vlm = self.go("read it", READ, DONE, path="")
        self.assertNotIn("Sekret77", "".join(vlm.prompts) + json.dumps(res))
        self.assertIn("so its text is not read", vlm.prompts[1])


class Zoom(H.Browser):
    def test_looking_is_allowed_when_nothing_may_be_pressed(self):
        res, vlm = self.go("price", READ, {"action": "zoom", "x": 310, "y": 210}, click(98), path="/survey", safety_mode_fn=lambda: "read_only")
        self.assertEqual((res["status"], res["category"], len(vlm.prompts)), ("blocked_safety", "read_only", 3))

    def test_that_part_at_full_size_with_secrets_covered(self):
        self.open("/small")
        im = Image.open(io.BytesIO(self.cdp.zoom_jpeg(310, 210))).convert("RGB")
        self.assertEqual(im.size, (960, 600))
        red = [(x, y) for x in range(0, 960, 4) for y in range(0, 600, 4) if im.getpixel((x, y))[0] > 180 and im.getpixel((x, y))[1] < 90]
        self.assertEqual((min(x for x, _ in red) // 8, max(y for _, y in red) // 8), (460 // 8, 316 // 8))  # twice as large, in the middle
        field_ = im.crop((280, 348, 660, 398)).convert("L")
        self.assertLess(max(field_.tobytes()), 60)

    def test_at_the_edge_it_stays_on_the_page(self):
        self.open("/small")
        self.assertEqual(Image.open(io.BytesIO(self.cdp.zoom_jpeg(0, 5000))).size, (960, 600))

    def test_when_the_page_cannot_be_checked_there_is_no_picture(self):
        self.open("/small")
        with mock.patch.object(L.CdpPageClient, "secret_rects", side_effect=[[], None]):
            self.assertEqual(self.cdp.zoom_jpeg(310, 210), b"")
        with mock.patch.object(L, "_mask_secret_pixels", return_value=L._WITHHELD_FRAME):
            self.assertEqual(self.cdp.zoom_jpeg(310, 210), b"")

    def test_a_page_that_does_not_answer_is_no_end_of_the_run(self):
        with mock.patch.object(L.CdpPageClient, "zoom_jpeg", lambda *a: b""), mock.patch.object(L.CdpPageClient, "read_text", side_effect=TimeoutError()):
            res, vlm = self.go("price", READ, {"action": "zoom", "x": 310, "y": 210}, DONE, path="/survey")
        self.assertEqual(res["status"], "done")
        with mock.patch.object(L.CdpPageClient, "screenshot_jpeg", side_effect=TimeoutError()):
            self.assertEqual(self.cdp.zoom_jpeg(310, 210), b"")
        real = L.CdpPageClient.call
        with mock.patch.object(L.CdpPageClient, "call", lambda c, m, *a, **k: {} if m == "Page.captureScreenshot" else real(c, m, *a, **k)):
            self.assertEqual(self.cdp.zoom_jpeg(310, 210), b"")

    def test_a_field_that_moves_meanwhile_is_covered_in_both_places(self):
        self.open("/small")
        for found in ([[[300, 200, 20, 20]], []], [[], [[300, 200, 20, 20]]]):
            with mock.patch.object(L.CdpPageClient, "secret_rects", side_effect=found):
                im = Image.open(io.BytesIO(self.cdp.zoom_jpeg(310, 210))).convert("L")
            self.assertLess(im.getpixel((480, 300)), 60)

    def test_it_comes_with_the_next_question_only(self):
        self.open("/small")
        seen = []

        class See(H.Vlm):
            def next_action(self, prompt_text, *a, **k):
                seen.append((prompt_text, k.get("zoom_bytes")))
                return super().next_action(prompt_text)
        with mock.patch.object(H, "Vlm", See):
            res, _ = self.go("price", {"action": "zoom", "x": 310, "y": 210}, {"action": "wait", "seconds": 0.5}, {"action": "zoom"}, DONE, path="")
        self.assertEqual([bool(z) for _, z in seen], [False, True, False, False])
        self.assertIn("The second picture is the part you zoomed into", seen[1][0])
        self.assertIn("nothing was zoomed", seen[3][0])

    def test_a_page_that_stays_the_same_is_zoomed_a_few_times_only(self):
        zoom = {"action": "zoom", "x": 310, "y": 210}
        _, vlm = self.go("price", *[zoom] * 4, {"action": "scroll", "direction": "down"}, zoom, DONE, path="/recipe")
        told = [p.split("PrevResult: ")[1].split("\n")[0] for p in vlm.prompts[1:]]
        self.assertEqual([t.startswith("zoomed in") for t in told], [True, True, True, False, False, True])

    def test_both_pictures_are_sent(self):
        sent = []

        def chat(client, body):
            sent.append([c["type"] for c in body["messages"][-1]["content"]])
            return {"choices": [{"message": {"content": '{"action":"back"}'}}]}, 1.0
        with mock.patch.object(L.LiveCuaVlmClient, "_post_chat", chat):
            vlm = L.LiveCuaVlmClient("http://127.0.0.1:9", "m")
            vlm.next_action("g", b"x", 8, 8, zoom_bytes=b"y")
            vlm.next_action("g", b"x", 8, 8)
            vlm.still_missing("g", "r", "s", "p", "t", b"x", "- n", b"y")
        self.assertEqual(sent, [["text", "image_url", "image_url"], ["text", "image_url"], ["text", "image_url", "image_url"]])


class Masked(H.Browser):
    def test_a_control_whose_name_looks_like_a_number_to_hide_can_be_pressed(self):
        for y, what in ((38, "2026-27 2025-26"), (98, "PIN: 48291"), (158, "4111")):
            res, vlm = self.go("press it", {**click(y), "x": 130}, DONE, path="/years")
            self.assertNotIn("ABORTED", vlm.prompts[1], what)
            self.assertIn("is a list" if y == 38 else "clicked", vlm.prompts[1])  # the first is a native list, whose popup no picture shows
            self.assertNotIn(f"clicked {what}", vlm.prompts[1])
            self.assertNotIn("clicked Card 4111", vlm.prompts[1])
        far = lambda _: {"action": "scroll_click", "id": next(i["id"] for i in self.cdp.page_map()["offscreen"] if i["name"].startswith("Key")), "why": "x"}  # noqa: E731
        _, vlm = self.go("press it", far, DONE, path="/years")
        self.assertIn("scroll_clicked Key <secret>", vlm.prompts[1])

    def test_another_control_there_by_now_is_still_refused_without_telling_its_number(self):
        def slid(_):
            self.js("document.querySelectorAll('button')[0].textContent = 'Delivery 4111 1111 1111 1111'")
            return {**click(98), "x": 130}
        self.open("/years")
        self.js("document.querySelectorAll('button')[0].textContent = 'Newsletter'")
        _, vlm = self.go("press it", slid, DONE, path="")
        self.assertIn("ABORTED_STALE_CLICK (expected 'Newsletter', now there: 'Delivery <secret>')", vlm.prompts[1])

        def gone(_):
            self.js("document.querySelectorAll('button')[1].textContent = 'Newsletter'")
            return {**click(158), "x": 130}
        _, vlm = self.go("press it", gone, DONE, path="/years")
        self.assertIn("ABORTED_STALE_CLICK (expected 'Card <secret>', now there: 'Newsletter')", vlm.prompts[1])


class Paying(H.Browser):
    def stopped(self, act, path):
        res, _ = self.go("see the prices", act, DONE, path=path)
        return res["status"] == "blocked_safety" and res["category"] == "financial"

    def test_a_buy_link_on_a_product_page_opens(self):
        self.assertFalse(self.stopped(click(38), "/product"))
        self.assertEqual(self.js("location.pathname + location.search"), "/shop/buy-tablet?size=11")

        def far(prompt):
            return {"action": "scroll_click", "id": next(i["id"] for i in self.cdp.page_map()["offscreen"] if i["name"] == "Buy tablet"), "why": "prices"}
        self.assertFalse(self.stopped(far, "/product"))
        self.assertEqual(self.js("location.search"), "?far=1")

    def test_every_other_buy_is_stopped(self):
        for y, why in ((98, "puts it in the cart"), (158, "a link with a script"), (218, "a button"), (278, "buy now"), (338, "another site"), (398, "in a form"), (458, "a link that is a button")):
            self.assertTrue(self.stopped(click(y), "/product"), why)
            self.assertEqual((self.js("location.pathname"), self.js("n")), ("/product", 0), why)
        self.assertTrue(self.stopped(click(38), "/product/card"))

    def test_sending_a_form_where_one_pays_is_stopped_whatever_it_says(self):
        enter = {"action": "click_type", "x": 100, "text": "x", "submit": True}
        for act, path in ((click(98), "/checkout/ship"), (click(398), "/checkout/ship"), ({**enter, "y": 38}, "/checkout/ship"), ({**enter, "y": 278}, "/checkout/ship"),
                          (click(98), "/plainform"), ({**enter, "y": 38}, "/plainform")):
            self.assertTrue(self.stopped(act, path), (act, path))
            self.assertEqual(self.js("location.pathname"), path)
        for act, path in ((click(218), "/checkout/ship"), (click(98), "/survey"), ({**enter, "y": 38}, "/survey")):
            self.assertFalse(self.stopped(act, path), (act, path))
            self.assertEqual(self.js("location.pathname"), "/found")


class Rules(unittest.TestCase):
    def check(self, name, url="https://www.shop.example/tablet", title="Tablet", **el):
        v = runner.SafetyGuard().check({"action": "click"}, {"name": name, "role": "link", **el}, title, "brave-browser", url)
        return v.allowed or v.category

    def test_words_that_pay(self):
        for name in ("Place order", "Place your order", "Pay now", "Pay $20", "Complete purchase", "Complete your order", "Checkout", "Check out", "Confirm payment", "Submit payment",
                     "Make a payment", "Confirm and pay", "Proceed to checkout", "Continue to payment", "Finalize booking", "Complete reservation", "Order now", "Buy", "Buy now", "Subscribe"):
            for more in ({}, {"href": "https://www.shop.example/x"} if "Buy" != name else {}):
                self.assertEqual(self.check(name, **more), "financial", name)
        for name in ("Order history", "Payment options explained", "Booking.com", "In order to win", "Make it yours", "Buying guide"):
            self.assertIs(self.check(name), True, name)

    def test_where_a_buy_link_may_lead(self):
        here = "https://www.shop.example"
        for href in ("/shop/buy-tablet/tablet-pro", "/tablet?color=blue", "/shop/goto/buy_tablet", "https://store.shop.example/tablet"):
            self.assertIs(self.check("Buy", href=here + href if href.startswith("/") else href), True, href)
        for href in (here + "/cart?add=1", here + "/checkout", here + "/shop/addToCart/4", here + "/x?step=payment", here + "/x%2Fcheckout", here + "/buy-now/4", here + "/one_click/4",
                     here + "/orders/new", here + "/bag", "https://other.example/tablet", "https://shop.example.evil.example/", "https://evilshop.example/", ""):
            self.assertEqual(self.check("Buy", href=href), "financial", href)
        ok = here + "/shop/tablet"
        self.assertEqual(self.check("Buy", href=ok, pays=True), "financial")
        self.assertEqual(self.check("Buy", href=ok, title="Your cart"), "financial")
        self.assertEqual(self.check("Buy", href=ok, url=here + "/checkout/2"), "financial")
        for name in ("Buy it now", "Buy with 1-Click", "Buy again", "Buy and pay later", "Buy and checkout", "Buy with one click"):
            self.assertEqual(self.check(name, href=ok), "financial", name)
        self.assertEqual(self.check("Buy and delete account", href=ok), "destructive")

    def test_desktop_windows_are_held_to_the_words_as_before(self):
        guard = runner.SafetyGuard()
        self.assertEqual(guard.check({"action": "click", "name": "Buy"}).category, "financial")
        self.assertEqual(guard.check({"action": "click"}, {"name": "Buy", "role": "push button"}, "Shop", "app").category, "financial")


class Consistent(unittest.TestCase):
    def test_looking_is_no_trouble_with_the_site(self):
        step = {"event": "run.step", "run_id": 1, "url": "https://shop.example/", "title": "t", "visual_diff": 0.0}
        got = W.extract_events([{"event": "run.start", "run_id": 1, "goal": "g"}, *({**step, "step": i, "action": {"action": k}, "outcome": "ok"} for i, k in enumerate(("read_text", "zoom", "read_text"), 1)),
                                {**step, "step": 4, "action": {"action": "done"}, "outcome": ""}])
        self.assertFalse(got["shop.example"]["friction"])

    def test_one_reply_without_an_action_does_not_end_a_task(self):
        class Mute(ScriptVlm):
            def next_action(self, **k):
                got = super().next_action(**k)
                if not got:
                    raise L.NoAction("cut off")
                return got
        for acts, kw, want in (([{}, DONE], {}, "done"), ([{}, {}], {}, "error"), ([{}, DONE], {"step_count": 1}, "error"), ([{}, {"action": "wait"}, {}, DONE], {}, "done")):
            vlm = Mute(*acts)
            res = L.run_live_cdp_goal("g", TAB, vlm_client=vlm, cdp_client=FakeCdp(), **kw)
            self.assertEqual(res["status"], want, acts)
        self.assertIn("your reply was no action", vlm.prompts[1])

    def test_the_check_sees_the_notes_and_what_was_read(self):
        asked = []

        class Real(L.LiveCuaVlmClient):
            left = [{"action": "read_text", "note": "none is marked for bicycles"}, {"action": "zoom", "x": 5, "y": 5}, {"action": "done", "summary": "Three bicycle garages: A, B, C"},
                    {"action": "cannot", "why": "none is for bicycles"}]

            def next_action(self, *a, **k):
                return dict(self.left.pop(0))

            def _ask(self, messages, max_tokens, effort="none", **more):
                asked.append((messages[0]["content"], max_tokens, effort))
                return json.dumps({"asked": "bicycle parking", "conditions": [{"is": "for bicycles", "met": False}], "missing": "notes say none is for bicycles"}), "stop", 1.0
        page = FakeCdp()
        page.read_text, page.zoom_jpeg = (lambda heading="": {"text": "Garage A\nGarage B"}), (lambda x, y: b"zoomed")
        res = L.run_live_cdp_goal("Find bicycle parking", TAB, vlm_client=Real("http://127.0.0.1:9", "m", reasoning_effort="low"), cdp_client=page)
        self.assertEqual((res["ok"], res["status"], len(asked)), (False, "cannot", 1))
        text = asked[0][0][0]["text"]
        self.assertIn("Its own notes from the way there:\n- none is marked for bicycles\n", text)
        self.assertIn("a note says that a condition is not met", text)
        self.assertIn("Garage A\nGarage B", text)
        self.assertEqual((len(asked[0][0]), asked[0][2]), (3, "low"))
        self.assertGreaterEqual(asked[0][1], 2000)

    def test_a_condition_that_is_not_met_is_missing(self):
        met, unmet = {"is": "in Rome", "met": True}, {"is": "for bicycles", "met": False}
        for said, want in (({"asked": "x", "conditions": [met, unmet], "missing": "none"}, (True, "not met: for bicycles")), ({"asked": "x", "conditions": [met], "missing": "none"}, (True, "")),
                           ({"asked": "x", "conditions": [unmet], "missing": "the price"}, (True, "the price")), ({"asked": "none", "conditions": [unmet], "missing": "none"}, (False, "")),
                           ({"asked": "x", "conditions": ["odd", None], "missing": "none"}, (True, "")), ({"asked": "x", "conditions": None}, (True, ""))):
            with mock.patch.object(L.LiveCuaVlmClient, "_ask", lambda *a, said=said, **k: (json.dumps(said), "stop", 1.0)):
                self.assertEqual(L.LiveCuaVlmClient("http://127.0.0.1:9", "m").still_missing("g", "r", "s", "p", "t", b"x"), want)

    def test_a_task_has_24_turns_and_counted_steps_only_a_few(self):
        for kw, n in (({}, 24), ({"step_count": 1}, 4), ({"step_count": 3}, 6)):
            vlm = ScriptVlm({"action": "wait", "seconds": 0.5})
            with mock.patch.object(L.threading.Event, "wait", lambda *a: False):
                L.run_live_cdp_goal("look around", TAB, vlm_client=vlm, cdp_client=FakeCdp(), **kw)
            self.assertEqual(len(vlm.prompts), n)
        with open(os.path.join(os.path.dirname(L.__file__), "oma_use_voice.py"), encoding="utf-8") as fh:
            self.assertIn("max_steps=24,", fh.read())


if __name__ == "__main__":
    unittest.main()
