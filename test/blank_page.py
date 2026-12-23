"""What a page client answers when a test has nothing special to say about it. Every input that goes out changes the page."""


class BlankPage:
    ws_url, view = "ws://127.0.0.1:9/devtools/page/T", 0
    url = "https://example.com/"

    def __init_subclass__(cls, **k):
        super().__init_subclass__(**k)
        for name in [n for n in vars(cls) if n.startswith("dispatch_")]:
            setattr(cls, name, cls._moving(vars(cls)[name]))

    @staticmethod
    def _moving(send):
        def sent(self, *a, **k):
            self.view += 1
            return send(self, *a, **k)
        return sent

    def is_hidden(self): return False
    def still_shows(self, stamp): return False
    def human_check(self): return False
    def answers_human_check(self, x=None, y=None): return False
    def secret_rects(self): return []
    def page_text(self): return [f"view {'i' * self.view}"]
    def quick_sig(self): return (self.url, 0, self.view, 0)
    def load_state(self): return (self.url, False, self.view)
    def action_target(self, x=None, y=None, el_id=None): return None
    def enter_target(self, x=None, y=None): return None
    def locate_offscreen(self, el_id): return None
    def link_at(self, x, y): return False
    def takes_text(self): return True
    def scroll_pos_at(self, x, y): return None
    def opened_tabs(self): return set()
    def call(self, *a, **k): return {}

    def dispatch_click(self, *a, **k): self.view += 1
    def dispatch_wheel(self, *a): self.view += 1
    def dispatch_key(self, combo): self.view += 1
    def dispatch_text(self, *a, **k): self.view += 1
    def dispatch_navigate(self, url): self.view += 1
