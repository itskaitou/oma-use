/* oma-use-core: the parts of oma-use that run all the time or on every call, without an interpreter. MIT License.
 *
 *   oma-use-core state|windows [options]      what the scripts of the same name print, in a few milliseconds
 *   oma-use-core watch -- <command...>        wait for layout changes, then run <command...> --close-ages A,B
 *   oma-use-core pointer <keepalive|move|click|scroll|drag> ...   lib/oma-use-bg-pointer.py, same arguments
 *
 * install.sh builds it when there is a C compiler. Everything also works without it, through the scripts: exit status 75
 * says "not me, use the script" and comes before any output. Needs only libc. Build: cc -O2 -o oma-use-core oma-use-core.c
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define USE_SCRIPT 75
#define COUNT(a) (sizeof(a) / sizeof *(a))

static void die(const char *fmt, ...) {
  va_list ap;
  va_start(ap, fmt);
  fputs("oma-use-core: ", stderr);
  vfprintf(stderr, fmt, ap);
  fputc('\n', stderr);
  va_end(ap);
  exit(1);
}

static void *xalloc(size_t n) {
  void *p = calloc(1, n ? n : 1);
  if (!p) die("out of memory");
  return p;
}

static double now(void) {
  struct timespec t;
  clock_gettime(CLOCK_MONOTONIC, &t);
  return t.tv_sec + t.tv_nsec / 1e9;
}

/* ---------- text that grows ---------- */

typedef struct { char *s; size_t n, cap; } Buf;

static void put(Buf *b, const char *s, size_t n) {
  if (b->n + n + 1 > b->cap) {
    b->cap = (b->n + n + 1) * 2;
    if (!(b->s = realloc(b->s, b->cap))) die("out of memory");
  }
  memcpy(b->s + b->n, s, n);
  b->s[b->n += n] = 0;
}
static void puts_(Buf *b, const char *s) { put(b, s, strlen(s)); }
static void putf(Buf *b, const char *fmt, ...) {
  char t[512];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(t, sizeof t, fmt, ap);
  va_end(ap);
  put(b, t, n < (int)sizeof t ? (size_t)n : sizeof t - 1);
}
static const char *str(Buf *b) { return b->s ? b->s : ""; }

static bool slurp(const char *path, Buf *b) {
  int fd = open(path, O_RDONLY | O_CLOEXEC);
  if (fd < 0) return false;
  char t[4096];
  ssize_t n;
  while ((n = read(fd, t, sizeof t)) > 0) put(b, t, (size_t)n);
  close(fd);
  return n == 0;
}

/* ---------- JSON: numbers stay as they were written ---------- */

typedef enum { NUL, FALSE_, TRUE_, NUM, STR, ARR, OBJ } Type;
typedef struct Json { Type t; char *s; char *key; struct Json *kid, *last, *next; } Json;

static void add(Json *to, char *key, Json *v) {
  v->key = key;
  if (to->last) to->last->next = v; else to->kid = v;
  to->last = v;
}
static Json *make(Type t, char *s) { Json *j = xalloc(sizeof *j); j->t = t; j->s = s; return j; }

static void utf8(Buf *b, unsigned c) {
  char o[4];
  if (c < 0x80) { o[0] = (char)c; put(b, o, 1); }
  else if (c < 0x800) { o[0] = (char)(0xC0 | c >> 6); o[1] = (char)(0x80 | (c & 63)); put(b, o, 2); }
  else if (c < 0x10000) { o[0] = (char)(0xE0 | c >> 12); o[1] = (char)(0x80 | (c >> 6 & 63)); o[2] = (char)(0x80 | (c & 63)); put(b, o, 3); }
  else { o[0] = (char)(0xF0 | c >> 18); o[1] = (char)(0x80 | (c >> 12 & 63)); o[2] = (char)(0x80 | (c >> 6 & 63)); o[3] = (char)(0x80 | (c & 63)); put(b, o, 4); }
}

/* Length of the valid UTF-8 character at s, 0 if there is none */
static int utf8_len(const unsigned char *s) {
  if (s[0] < 0x80) return 1;
  int n = s[0] >= 0xF0 && s[0] < 0xF5 ? 4 : s[0] >= 0xE0 && s[0] < 0xF0 ? 3 : s[0] >= 0xC2 && s[0] < 0xE0 ? 2 : 0;
  for (int i = 1; i < n; i++) if ((s[i] & 0xC0) != 0x80) return 0;
  if ((s[0] == 0xE0 && s[1] < 0xA0) || (s[0] == 0xED && s[1] > 0x9F) || (s[0] == 0xF0 && s[1] < 0x90) || (s[0] == 0xF4 && s[1] > 0x8F)) return 0;
  return n;
}
static void put_clean(Buf *b, const char *s) {  /* titles can be cut in the middle of a character */
  while (*s) {
    int n = utf8_len((const unsigned char *)s);
    if (n) put(b, s, (size_t)n); else puts_(b, "\xEF\xBF\xBD");
    s += n ? n : 1;
  }
}

static const char *ws(const char *p) { while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') p++; return p; }

static bool hex4(const char *p, unsigned *out) {
  *out = 0;
  for (int i = 0; i < 4; i++) {
    if (!isxdigit((unsigned char)p[i])) return false;
    *out = *out * 16 + (unsigned)(isdigit((unsigned char)p[i]) ? p[i] - '0' : (p[i] | 32) - 'a' + 10);
  }
  return true;
}

static char *parse_str(const char **pp) {
  const char *p = *pp + 1;
  Buf raw = {0}, b = {0};
  while (*p && *p != '"') {
    if (*p != '\\') { put(&raw, p++, 1); continue; }
    p++;
    static const char from[] = "\"\\/bfnrt", to[] = "\"\\/\b\f\n\r\t";
    const char *hit = *p ? strchr(from, *p) : NULL;
    unsigned c, d;
    if (hit) { put(&raw, &to[hit - from], 1); p++; }
    else if (*p == 'u' && hex4(p + 1, &c)) {
      p += 5;
      if (c >= 0xD800 && c < 0xDC00 && p[0] == '\\' && p[1] == 'u' && hex4(p + 2, &d) && d >= 0xDC00 && d < 0xE000) { c = 0x10000 + ((c - 0xD800) << 10) + (d - 0xDC00); p += 6; }
      if ((c >= 0xD800 && c < 0xE000) || !c) c = 0xFFFD;
      utf8(&raw, c);
    } else return NULL;
  }
  if (*p != '"') return NULL;
  *pp = p + 1;
  put_clean(&b, str(&raw));
  free(raw.s);
  return b.s ? b.s : xalloc(1);
}

static Json *parse(const char **pp, int depth) {
  const char *p = ws(*pp);
  Json *j = NULL;
  if (depth > 60) return NULL;
  if (*p == '{' || *p == '[') {
    bool obj = *p == '{';
    char end = obj ? '}' : ']';
    j = make(obj ? OBJ : ARR, NULL);
    p = ws(p + 1);
    if (*p == end) { *pp = p + 1; return j; }
    for (;;) {
      char *key = NULL;
      p = ws(p);
      if (obj) {
        if (*p != '"' || !(key = parse_str(&p))) return NULL;
        p = ws(p);
        if (*p++ != ':') return NULL;
      }
      Json *v = parse(&p, depth + 1);
      if (!v) return NULL;
      add(j, key, v);
      p = ws(p);
      if (*p == ',') { p++; continue; }
      if (*p != end) return NULL;
      *pp = p + 1;
      return j;
    }
  }
  if (*p == '"') {
    char *s = parse_str(&p);
    if (!s) return NULL;
    j = make(STR, s);
  } else if (!strncmp(p, "true", 4)) { j = make(TRUE_, NULL); p += 4; }
  else if (!strncmp(p, "false", 5)) { j = make(FALSE_, NULL); p += 5; }
  else if (!strncmp(p, "null", 4)) { j = make(NUL, NULL); p += 4; }
  else {
    size_t n = strspn(p, "-+0123456789.eE");
    if (!n) return NULL;
    j = make(NUM, strndup(p, n));
    p += n;
  }
  *pp = p;
  return j;
}

static Json *get(Json *o, const char *key) {
  if (o && o->t == OBJ) for (Json *k = o->kid; k; k = k->next) if (!strcmp(k->key, key)) return k;
  return NULL;
}
static Json *at(Json *a, int i) {
  if (!a || a->t != ARR) return NULL;
  Json *k = a->kid;
  while (k && i-- > 0) k = k->next;
  return k;
}
static double num(Json *j, double or) { return j && j->t == NUM ? atof(j->s) : or; }
static const char *text(Json *j, const char *or) { return j && j->t == STR ? j->s : or; }
static bool truthy(Json *j) { return j && j->t != NUL && j->t != FALSE_; }
static const char *shown(Json *j) {  /* jq's tostring for what we print */
  if (!j || j->t == NUL) return "null";
  return j->t == TRUE_ ? "true" : j->t == FALSE_ ? "false" : j->s ? j->s : "";
}
static Json *copy(Json *j) {
  Json *c = make(j ? j->t : NUL, j ? j->s : NULL);
  if (j) for (Json *k = j->kid; k; k = k->next) add(c, k->key, copy(k));
  return c;
}
static void set(Json *o, const char *key, Json *v) { add(o, (char *)key, v); }

static void write_str(Buf *b, const char *s) {
  puts_(b, "\"");
  for (; *s; s++) {
    unsigned char c = (unsigned char)*s;
    static const char what[] = "\"\\\b\f\n\r\t", as[] = "\"\\bfnrt";
    const char *hit = strchr(what, c);
    if (hit) { char e[2] = {'\\', as[hit - what]}; put(b, e, 2); }
    else if (c < 32 || c == 127) putf(b, "\\u%04x", c);
    else put(b, s, 1);
  }
  puts_(b, "\"");
}
static void write_json(Buf *b, Json *j, int in) {
  if (j->t == STR) { write_str(b, j->s); return; }
  if (j->t != ARR && j->t != OBJ) { puts_(b, shown(j)); return; }
  const char *o = j->t == ARR ? "[]" : "{}";
  if (!j->kid) { puts_(b, o); return; }
  put(b, o, 1);
  for (Json *k = j->kid; k; k = k->next) {
    putf(b, "\n%*s", in + 2, "");
    if (j->t == OBJ) { write_str(b, k->key); puts_(b, ": "); }
    write_json(b, k, in + 2);
    if (k->next) puts_(b, ",");
  }
  putf(b, "\n%*s", in, "");
  put(b, o + 1, 1);
}

/* ---------- Hyprland's sockets ---------- */

static bool hypr_path(char *out, size_t n, const char *name) {
  const char *rt = getenv("XDG_RUNTIME_DIR"), *sig = getenv("HYPRLAND_INSTANCE_SIGNATURE");
  if (!sig || !*sig) return false;
  char own[64];
  if (!rt || !*rt) { snprintf(own, sizeof own, "/run/user/%u", getuid()); rt = own; }
  return (size_t)snprintf(out, n, "%s/hypr/%s/%s", rt, sig, name) < n;
}

static int dial(const char *path, double timeout) {
  struct sockaddr_un a = {.sun_family = AF_UNIX};
  if (strlen(path) >= sizeof a.sun_path) return -1;
  strcpy(a.sun_path, path);
  int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
  if (fd < 0) return -1;
  struct timeval t = {(time_t)timeout, (suseconds_t)((timeout - (time_t)timeout) * 1e6)};
  setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &t, sizeof t);
  setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &t, sizeof t);
  if (connect(fd, (struct sockaddr *)&a, sizeof a) < 0) { close(fd); return -1; }
  return fd;
}

static bool send_all(int fd, const void *p, size_t n) {
  while (n) {
    ssize_t k = send(fd, p, n, MSG_NOSIGNAL);
    if (k <= 0) { if (k < 0 && errno == EINTR) continue; return false; }
    p = (const char *)p + k;
    n -= (size_t)k;
  }
  return true;
}

/* All questions in one go, so the answers belong to one moment */
static bool ask_hypr(const char *batch, Json **out, int n) {
  char path[256], t[16384];
  if (!hypr_path(path, sizeof path, ".socket.sock")) return false;
  int fd = dial(path, 3);
  if (fd < 0) return false;
  Buf b = {0};
  ssize_t k = -1;
  if (send_all(fd, batch, strlen(batch))) while ((k = recv(fd, t, sizeof t, 0)) > 0) put(&b, t, (size_t)k);
  close(fd);
  if (k < 0) return false;
  const char *p = str(&b);
  for (int i = 0; i < n; i++) if (!(out[i] = parse(&p, 0))) return false;
  return true;
}

/* ---------- what runs in a window ---------- */

typedef struct { int pid; char comm[64]; int tpgid; } Proc;

static bool read_proc(int pid, Proc *p) {
  char path[64];
  Buf b = {0};
  snprintf(path, sizeof path, "/proc/%d/stat", pid);
  bool ok = slurp(path, &b);
  char *a = ok ? strchr(b.s, '(') : NULL, *z = a ? strrchr(b.s, ')') : NULL;
  if (z) {
    *z = 0;
    p->pid = pid;
    snprintf(p->comm, sizeof p->comm, "%s", a + 1);
    if (sscanf(z + 1, " %*c %*d %*d %*d %*d %d", &p->tpgid) != 1) p->tpgid = -1;
  }
  free(b.s);
  return z != NULL;
}

static int by_int(const void *a, const void *b) { return *(const int *)a - *(const int *)b; }

static int children(int pid, int *out, int max) {
  char path[300];
  int n = 0;
  snprintf(path, sizeof path, "/proc/%d/task", pid);
  DIR *d = opendir(path);
  if (!d) return 0;
  for (struct dirent *e; (e = readdir(d));) {
    if (!isdigit((unsigned char)e->d_name[0])) continue;
    Buf b = {0};
    snprintf(path, sizeof path, "/proc/%d/task/%s/children", pid, e->d_name);
    if (slurp(path, &b)) for (char *s = strtok(b.s, " "); s && n < max; s = strtok(NULL, " ")) if (atoi(s) > 0) out[n++] = atoi(s);
    free(b.s);
  }
  closedir(d);
  qsort(out, (size_t)n, sizeof *out, by_int);
  return n;
}

static bool one_of(const char *s, const char *const *list, size_t n) {
  for (size_t i = 0; i < n; i++) if (!strcmp(s, list[i])) return true;
  return false;
}
static bool is_shell(const char *c) {
  static const char *const s[] = {"bash", "zsh", "fish", "sh", "dash", "nu", "elvish"};
  return one_of(c, s, COUNT(s));
}

/* "program first-argument", at most 48 characters; false if the process has no arguments to show */
static bool short_cmd(int pid, Buf *out) {
  char path[64];
  Buf b = {0}, c = {0};
  Proc p;
  snprintf(path, sizeof path, "/proc/%d/cmdline", pid);
  if (pid <= 0 || !slurp(path, &b)) return false;
  while (b.n && (!b.s[b.n - 1] || b.s[b.n - 1] == ' ')) b.n--;
  if (!b.n) {
    free(b.s);
    if (!read_proc(pid, &p)) return false;
    putf(out, "[%s]", p.comm);
    return true;
  }
  b.s[b.n] = 0;
  for (size_t i = 0; i < b.n; i++) if (!b.s[i]) b.s[i] = ' '; else if ((unsigned char)b.s[i] < 32 && b.s[i] != '\t') b.s[i] = '?';
  char *arg = strpbrk(b.s, " \t"), *prog, *home = getenv("HOME");
  if (arg) { *arg++ = 0; arg += strspn(arg, " \t"); arg[strcspn(arg, " \t")] = 0; }
  prog = strrchr(b.s, '/');
  put_clean(&c, prog ? prog + 1 : b.s);
  if (arg) {
    size_t h = home ? strlen(home) : 0;
    puts_(&c, " ");
    if (h && !strncmp(arg, home, h) && arg[h] == '/') { puts_(&c, "~"); arg += h; }
    put_clean(&c, arg);
  }
  const char *s = str(&c), *cut = NULL;
  int n = 0;
  for (; *s; s += utf8_len((const unsigned char *)s)) if (n++ == 47) cut = s;
  if (n > 48) { put(out, c.s, (size_t)(cut - c.s)); puts_(out, "…"); } else puts_(out, str(&c));
  free(b.s);
  free(c.s);
  return true;
}

static char *running(int pid) {
  Buf out = {0};
  Proc p, k;
  int kids[512];
  if (pid <= 0 || !read_proc(pid, &p)) return xalloc(1);
  int n = children(pid, kids, COUNT(kids));
  for (int i = 0; i < n; i++) {
    if (!read_proc(kids[i], &k) || !is_shell(k.comm)) continue;
    int sub[64];  /* a terminal: what its shell runs in front, else the shell's first child, else the shell */
    if (k.tpgid > 0 && k.tpgid != k.pid && short_cmd(k.tpgid, &out)) return out.s;
    if (children(k.pid, sub, COUNT(sub)) && short_cmd(sub[0], &out)) return out.s;
    puts_(&out, k.comm);
    return out.s;
  }
  put_clean(&out, p.comm);
  return out.s ? out.s : xalloc(1);
}

/* ---------- windows ---------- */

typedef struct { const char *scope; bool proc, json; } Opts;

static int window_order(const void *a, const void *b) {
  Json *x = *(Json *const *)a, *y = *(Json *const *)b;
  double d = num(get(x, "workspace"), 0) - num(get(y, "workspace"), 0);
  for (int i = 0; i < 2 && !d; i++) d = num(at(get(x, "at"), i), 0) - num(at(get(y, "at"), i), 0);
  if (!d) d = num(get(x, "_"), 0) - num(get(y, "_"), 0);
  return d < 0 ? -1 : d > 0;
}

static Json *list_windows(Json *clients, Json *monitors, Json *active_ws, Json *active_win, Opts *o) {
  const char *want = o->scope, *front = text(get(active_win, "address"), "");
  bool visible = !strcmp(want, "visible");
  if (!strcmp(want, "active")) want = shown(get(active_ws, "id")); else if (!strcmp(want, "all")) want = "";
  int n = 0;
  for (Json *c = clients->kid; c; c = c->next) n++;
  Json **all = xalloc(sizeof *all * (size_t)(n + 1));
  int k = 0, seen = 0;
  for (Json *c = clients->kid; c; c = c->next) {
    Json *id = get(get(c, "workspace"), "id"), *name = get(get(c, "workspace"), "name"), *w = make(OBJ, NULL);
    bool in = false;
    if (visible) { for (Json *m = monitors->kid; m && !in; m = m->next) in = num(get(get(m, "activeWorkspace"), "id"), -1e9) == num(id, -2e9); }
    else in = !*want || !strcmp(shown(id), want) || !strcmp(text(name, ""), want);
    seen++;
    if (!in) continue;
    static const char *const keys[] = {"monitor", "at", "size", "class", "title", "floating", "pinned", "fullscreen"};
    set(w, "address", copy(get(c, "address")));
    set(w, "workspace", copy(id));
    set(w, "workspaceName", copy(name));
    for (size_t i = 0; i < COUNT(keys); i++) set(w, keys[i], copy(get(c, keys[i])));
    set(w, "focused", make(!strcmp(text(get(c, "address"), "-"), front) ? TRUE_ : FALSE_, NULL));
    set(w, "pid", copy(get(c, "pid")));
    if (o->proc) set(w, "proc", make(STR, running((int)num(get(c, "pid"), 0))));
    char *no = xalloc(16);
    snprintf(no, 16, "%d", seen);
    set(w, "_", make(NUM, no));
    all[k++] = w;
  }
  qsort(all, (size_t)k, sizeof *all, window_order);
  Json *out = make(ARR, NULL);
  for (int i = 0; i < k; i++) {
    Json *p = all[i]->kid;
    while (p->next != all[i]->last) p = p->next;  /* drop "_" */
    p->next = NULL;
    all[i]->last = p;
    all[i]->next = NULL;
    add(out, NULL, all[i]);
  }
  return out;
}

static void cell(Buf *b, const char *s, int width) {
  int n = 0;
  for (; *s; s++) {
    static const char what[] = "\\\t\n\r", as[] = "\\tnr";
    const char *hit = strchr(what, *s);
    if (hit) { char e[2] = {'\\', as[hit - what]}; put(b, e, 2); n += 2; continue; }
    put(b, s, 1);
    n += (*s & 0xC0) != 0x80;
  }
  if (width) putf(b, "%*s ", width > n ? width - n : 0, "");
}

static void window_table(Buf *b, Json *wins, bool proc) {
  for (Json *w = wins->kid; w; w = w->next) {
    char t[600];
    snprintf(t, sizeof t, "%s%s", truthy(get(w, "focused")) ? "*" : " ", text(get(w, "address"), ""));
    cell(b, t, 16);
    snprintf(t, sizeof t, "ws:%s", shown(get(w, "workspace")));
    cell(b, t, 6);
    snprintf(t, sizeof t, "%s,%s", shown(at(get(w, "at"), 0)), shown(at(get(w, "at"), 1)));
    cell(b, t, 11);
    snprintf(t, sizeof t, "%sx%s", shown(at(get(w, "size"), 0)), shown(at(get(w, "size"), 1)));
    cell(b, t, 11);
    snprintf(t, sizeof t, "%c%c", truthy(get(w, "floating")) ? 'F' : '-', truthy(get(w, "pinned")) ? 'P' : '-');
    cell(b, t, 3);
    cell(b, text(get(w, "class"), "-"), proc ? 28 : 32);
    if (proc) cell(b, text(get(w, "proc"), "-"), 34);
    cell(b, text(get(w, "title"), ""), 0);
    puts_(b, "\n");
  }
}

/* ---------- the tiling tree: extract_dwindle_tree() and format_extracted_tree() of the Python side ---------- */

typedef struct { const char *addr; int x0, y0, x1, y1; } Rect;
typedef struct Node { const char *leaf; char dir; double ratio; struct Node *a, *b; } Node;

static double rounded(double v, int digits) { char t[64]; snprintf(t, sizeof t, "%.*f", digits, v); return atof(t); }
static int imax(int a, int b) { return a > b ? a : b; }
static int imin(int a, int b) { return a < b ? a : b; }

static void sort_rects(Rect *r, int n, bool by_y) {  /* insertion: stable, and there are few windows */
  for (int i = 1; i < n; i++) {
    Rect t = r[i];
    int j = i;
    for (; j > 0; j--) {
      Rect *p = &r[j - 1];
      int d = by_y ? p->y0 - t.y0 : p->x0 - t.x0;
      if (!d) d = by_y ? p->x0 - t.x0 : p->y0 - t.y0;
      if (d <= 0) break;
      r[j] = *p;
    }
    r[j] = t;
  }
}

static Node *tree(const Rect *in, int n) {
  if (n <= 0) return NULL;
  Node *t = xalloc(sizeof *t);
  if (n == 1) { t->leaf = in->addr; return t; }
  size_t size = sizeof(Rect) * (unsigned)n;
  Rect *byx = xalloc(size), *byy = xalloc(size);
  int x0 = in->x0, y0 = in->y0, x1 = in->x1, y1 = in->y1, cut = 0;
  for (int i = 0; i < n; i++) { x0 = imin(x0, in[i].x0); y0 = imin(y0, in[i].y0); x1 = imax(x1, in[i].x1); y1 = imax(y1, in[i].y1); }
  int w = imax(1, x1 - x0), h = imax(1, y1 - y0);
  double best = 9;
  memcpy(byx, in, size);
  sort_rects(byx, n, false);
  memcpy(byy, in, size);
  sort_rects(byy, n, true);
  for (int v = 0; v < 2; v++) {
    Rect *r = v ? byy : byx;
    for (int i = 1; i < n; i++) {
      int hi = -(1 << 30), lo = 1 << 30;
      for (int k = 0; k < i; k++) hi = imax(hi, v ? r[k].y1 : r[k].x1);
      for (int k = i; k < n; k++) lo = imin(lo, v ? r[k].y0 : r[k].x0);
      if (hi > lo + 4) continue;
      double ratio = ((hi + lo) / 2.0 - (v ? y0 : x0)) / (v ? h : w);
      ratio = ratio < 0.05 ? 0.05 : ratio > 0.95 ? 0.95 : ratio;
      double score = rounded(fabs(ratio - 0.5), 3);
      if (score < best) { best = score; cut = i; t->dir = v ? 'v' : 'h'; t->ratio = rounded(ratio, 4); }
    }
  }
  Rect *use = t->dir == 'v' ? byy : byx;
  if (!cut) { cut = n / 2; t->dir = w >= h ? 'h' : 'v'; t->ratio = 0.5; use = byx; }
  t->a = tree(use, cut);
  t->b = tree(use + cut, n - cut);
  free(byx);
  free(byy);
  return t;
}

static void tree_text(Buf *b, Node *t) {
  if (!t) return;
  if (t->leaf) { puts_(b, t->leaf); return; }
  bool share = fabs(t->ratio - 0.5) > 0.04;
  int pct = (int)nearbyint(t->ratio * 100);
  if (share) puts_(b, "(");
  for (int i = 0; i < 2; i++) {
    Node *k = i ? t->b : t->a, *other = i ? t->a : t->b;
    bool wrap = !k->leaf && (k->dir != t->dir || other->leaf);
    if (i) puts_(b, t->dir == 'h' ? " | " : " / ");
    if (wrap) puts_(b, "(");
    tree_text(b, k);
    if (wrap) puts_(b, ")");
    if (share) putf(b, ":%d", i ? 100 - pct : pct);
  }
  if (share) puts_(b, ")");
}

static Json *trees_of(Json *wins) {  /* the windows come sorted by workspace */
  Json *out = make(OBJ, NULL);
  int n = 0;
  for (Json *w = wins->kid; w; w = w->next) n++;
  Rect *r = xalloc(sizeof *r * (size_t)(n + 1));
  for (Json *w = wins->kid; w;) {
    Json *ws_id = get(w, "workspace");
    double id = num(ws_id, -1);
    int k = 0;
    for (; w && num(get(w, "workspace"), -1) == id; w = w->next) {
      if (truthy(get(w, "floating"))) continue;
      int x = (int)num(at(get(w, "at"), 0), 0), y = (int)num(at(get(w, "at"), 1), 0);
      r[k++] = (Rect){text(get(w, "address"), "?"), x, y, x + imax(1, (int)num(at(get(w, "size"), 0), 0)), y + imax(1, (int)num(at(get(w, "size"), 1), 0))};
    }
    if (id <= 0) continue;
    Buf b = {0};
    tree_text(&b, tree(r, k));
    add(out, ws_id->s, make(STR, b.s ? b.s : xalloc(1)));
  }
  return out;
}

/* ---------- is the screen being recorded ---------- */

static bool succeeds(char *const argv[]) {
  pid_t p = fork();
  if (!p) {
    int nul = open("/dev/null", O_RDWR);
    dup2(nul, 0); dup2(nul, 1); dup2(nul, 2);
    execvp(argv[0], argv);
    _exit(127);
  }
  int st = 1;
  while (p > 0 && waitpid(p, &st, 0) < 0 && errno == EINTR) {}
  return p > 0 && WIFEXITED(st) && !WEXITSTATUS(st);
}

/* Asking Omarchy takes 30 ms or more, and the answer is no unless one of these programs runs */
static bool recorder_runs(void) {
  static const char *const names[] = {"gpu-screen-reco", "wf-recorder", "wl-screenrec", "ffmpeg", "obs"};
  DIR *d = opendir("/proc");
  if (!d) return true;
  bool hit = false;
  for (struct dirent *e; !hit && (e = readdir(d));) {
    if (!isdigit((unsigned char)e->d_name[0])) continue;
    char path[300], c[32];
    snprintf(path, sizeof path, "/proc/%s/comm", e->d_name);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    ssize_t n = fd < 0 ? 0 : read(fd, c, sizeof c - 1);
    if (fd >= 0) close(fd);
    if (n <= 0) continue;
    c[n - (c[n - 1] == '\n')] = 0;
    hit = one_of(c, names, COUNT(names));
  }
  closedir(d);
  return hit;
}

static bool recording(void) {
  char path[300];
  const char *dir = getenv("XDG_RUNTIME_DIR");
  if (!dir || !*dir) dir = getenv("TMPDIR");
  snprintf(path, sizeof path, "%s/oma-use-record.json", dir && *dir ? dir : "/tmp");
  Buf b = {0};
  if (slurp(path, &b)) {
    const char *p = str(&b), *mode = text(get(parse(&p, 0), "mode"), "");
    if (!strcmp(mode, "wf-recorder") && succeeds((char *[]){"systemctl", "--user", "is-active", "--quiet", "oma-use-record.service", NULL})) return true;
  }
  return recorder_runs() && succeeds((char *[]){"omarchy", "capture", "screenrecording", "--status", NULL});
}

/* ---------- state and windows ---------- */

static bool parse_opts(int argc, char **argv, Opts *o, bool state) {
  for (int i = 0; i < argc; i++) {
    const char *a = argv[i];
    if ((!strcmp(a, "-w") || !strcmp(a, "--workspace")) && i + 1 < argc) o->scope = argv[++i];
    else if (!strncmp(a, "--workspace=", 12)) o->scope = a + 12;
    else if (!strcmp(a, "-j") || !strcmp(a, "--json")) o->json = true;
    else if (!state && (!strcmp(a, "-p") || !strcmp(a, "--proc"))) o->proc = true;
    else return false;  /* help and mistakes: the script has the words for them */
  }
  return true;
}

static int emit(Buf *b) {
  const char *p = str(b);
  size_t n = b->n;
  while (n) {
    ssize_t k = write(1, p, n);
    if (k < 0) { if (errno == EINTR) continue; return 1; }
    p += k;
    n -= (size_t)k;
  }
  return 0;
}

static int cmd_windows(int argc, char **argv) {
  Opts o = {.scope = "all"};
  Json *r[4];
  if (!parse_opts(argc, argv, &o, false)) return USE_SCRIPT;
  if (!ask_hypr("[[BATCH]]j/monitors ; j/activeworkspace ; j/activewindow ; j/clients", r, 4) || r[3]->t != ARR || r[0]->t != ARR) return USE_SCRIPT;
  Json *wins = list_windows(r[3], r[0], r[1], r[2], &o);
  Buf b = {0};
  if (o.json) { write_json(&b, wins, 0); puts_(&b, "\n"); } else window_table(&b, wins, o.proc);
  return emit(&b);
}

static int cmd_state(int argc, char **argv) {
  Opts o = {.scope = "visible", .proc = true};
  Json *r[6];
  if (!parse_opts(argc, argv, &o, true)) return USE_SCRIPT;
  if (!ask_hypr("[[BATCH]]j/monitors ; j/activeworkspace ; j/activewindow ; j/clients ; j/cursorpos ; j/getoption general:layout", r, 6) || r[3]->t != ARR || r[0]->t != ARR) return USE_SCRIPT;
  Json *mons = r[0], *ws_now = r[1], *wins = list_windows(r[3], mons, ws_now, r[2], &o);
  const char *layout = text(get(r[5], "str"), "dwindle");
  Json *trees = strcmp(layout, "dwindle") ? make(OBJ, NULL) : trees_of(wins);
  bool rec = recording();
  Buf b = {0};
  if (o.json) {
    Json *s = make(OBJ, NULL), *ms = make(ARR, NULL), *aw = make(OBJ, NULL), *front = get(r[2], "address");
    for (Json *m = mons->kid; m; m = m->next) {
      static const char *const keys[] = {"name", "width", "height", "scale", "focused"};
      Json *x = make(OBJ, NULL);
      for (size_t i = 0; i < COUNT(keys); i++) set(x, keys[i], copy(get(m, keys[i])));
      set(x, "activeWorkspace", copy(get(get(m, "activeWorkspace"), "id")));
      add(ms, NULL, x);
    }
    static const char *const keys[] = {"id", "name", "monitor", "windows"};
    for (size_t i = 0; i < COUNT(keys); i++) set(aw, keys[i], copy(get(ws_now, keys[i])));
    set(s, "monitors", ms);
    set(s, "activeWorkspace", aw);
    set(s, "activeWindow", copy(front));
    set(s, "layout", make(STR, (char *)layout));
    set(s, "recording", make(rec ? TRUE_ : FALSE_, NULL));
    set(s, "cursor", copy(r[4]));
    set(s, "trees", trees);
    set(s, "windows", wins);
    write_json(&b, s, 0);
    puts_(&b, "\n");
    return emit(&b);
  }
  int n = 0, nm = 0;
  double ids[64];
  puts_(&b, "MONITORS   ");
  for (Json *m = mons->kid; m; m = m->next) {
    if (nm) puts_(&b, " | ");
    putf(&b, "%s %sx%s@%s ws:%s%s", text(get(m, "name"), ""), shown(get(m, "width")), shown(get(m, "height")),
         truthy(get(m, "scale")) ? shown(get(m, "scale")) : "1", shown(get(get(m, "activeWorkspace"), "id")), truthy(get(m, "focused")) ? "*" : "");
    if (nm < 64) ids[nm++] = num(get(get(m, "activeWorkspace"), "id"), 0);
  }
  for (Json *w = wins->kid; w; w = w->next) n++;
  putf(&b, "\nWORKSPACE  ws:%s", shown(get(ws_now, "id")));
  if (!strcmp(o.scope, "visible") && nm > 1) {
    puts_(&b, "* (visible:");
    double last = -1e18;
    for (int i = 0, k = 0; i < nm; i++) {  /* each once, in order */
      double next = 1e18;
      for (int j = 0; j < nm; j++) if (ids[j] > last && ids[j] < next) next = ids[j];
      if (next == 1e18) break;
      putf(&b, "%s%.0f", k++ ? "," : "", last = next);
    }
    puts_(&b, ")");
  }
  putf(&b, "  layout:%s  windows:%d  recording:%s  cursor:%s,%s\n", layout, n, rec ? "recording" : "idle",
       get(r[4], "x") ? shown(get(r[4], "x")) : "0", get(r[4], "y") ? shown(get(r[4], "y")) : "0");
  for (Json *t = trees->kid; t; t = t->next) if (*t->s) { putf(&b, "TREE       ws:%s  ", t->key); puts_(&b, t->s); puts_(&b, "\n"); }
  window_table(&b, wins, true);
  return emit(&b);
}

/* ---------- watch: save the layout after it changed ---------- */

static volatile sig_atomic_t stopped;
static void on_stop(int s) { (void)s; stopped = 1; }

static double debounce(void) {
  char path[4200];
  const char *env = getenv("OMA_USE_LAYOUT_CONFIG"), *cfg = getenv("XDG_CONFIG_HOME"), *home = getenv("HOME");
  if (env && *env) snprintf(path, sizeof path, "%s", env);
  else if (cfg && *cfg) snprintf(path, sizeof path, "%s/oma-use/layout.json", cfg);
  else snprintf(path, sizeof path, "%s/.config/oma-use/layout.json", home ? home : "");
  Buf b = {0};
  double v = 2;
  if (slurp(path, &b)) {  /* only this one number is needed, so no parsing in a process that stays for weeks */
    const char *p = strstr(str(&b), "\"debounce_sec\"");
    if (p && (p = strchr(p + 14, ':'))) { char *e; double got = strtod(p + 1, &e); if (e != p + 1) v = got; }
  }
  free(b.s);
  return v < 0.05 ? 0.05 : v > 3600 ? 3600 : v;
}

#define CLOSES 32
#define TITLE_FIRST 6.0   /* a browser writes a new address to its session file after a few seconds */
#define TITLE_AGAIN 60.0  /* titles that change all the time (spinners, clocks) do not save all the time */

static void save_layout(char **cmd, int n, const double *closes, double t) {
  char **argv = xalloc(sizeof *argv * (size_t)(n + 3));
  Buf ages = {0};
  puts_(&ages, "");
  for (int i = 0; i < CLOSES; i++) if (closes[i] && t - closes[i] < 10) putf(&ages, "%s%.2f", ages.n ? "," : "", t - closes[i]);
  memcpy(argv, cmd, sizeof *argv * (size_t)n);
  argv[n] = "--close-ages";
  argv[n + 1] = ages.s;
  succeeds(argv);
  free(ages.s);
  free(argv);
}

static int cmd_watch(int argc, char **argv) {
  if (argc && !strcmp(argv[0], "--")) { argc--; argv++; }
  if (!argc) die("watch needs a command");
  struct sigaction sa = {.sa_handler = on_stop};
  sigaction(SIGTERM, &sa, NULL);
  sigaction(SIGINT, &sa, NULL);
  char path[256];
  if (!hypr_path(path, sizeof path, ".socket2.sock")) return USE_SCRIPT;
  static const char *const events[] = {"openwindow", "closewindow", "movewindow", "movewindowv2", "workspace", "workspacev2", "changefloatingmode",
                                       "fullscreen", "monitoradded", "monitorremoved", "moveintogroup", "moveoutofgroup"};
  double closes[CLOSES] = {0}, due = 0, title_saved = -1e9;
  int nclose = 0;
  while (!stopped) {
    int fd = dial(path, 5);
    if (fd < 0) { poll(NULL, 0, 2000); continue; }
    char line[256], t[4096];
    size_t have = 0;
    bool title_only = false;
    due = 0;
    while (!stopped) {
      struct pollfd p = {fd, POLLIN, 0};
      double left = due ? due - now() : 0;
      int r = poll(&p, 1, due ? left > 0 ? (int)(left * 1000) + 1 : 0 : -1);
      if (r < 0 && errno != EINTR) break;
      if (r > 0) {
        ssize_t n = recv(fd, t, sizeof t, 0);
        if (n <= 0) break;
        double at_ = now();
        for (ssize_t i = 0; i < n; i++) {
          if (t[i] != '\n') { if (have < sizeof line - 1) line[have++] = t[i]; continue; }  /* only the start of a line matters */
          line[have] = 0;
          have = 0;
          char *e = strstr(line, ">>");
          if (e) *e = 0;
          if (!strcmp(line, "closewindow")) closes[nclose++ % CLOSES] = at_;
          if (one_of(line, events, COUNT(events))) { due = at_ + debounce(); title_only = false; }
          else if (!due && (!strcmp(line, "windowtitle") || !strcmp(line, "windowtitlev2"))) {
            due = title_saved + TITLE_AGAIN > at_ + TITLE_FIRST ? title_saved + TITLE_AGAIN : at_ + TITLE_FIRST;
            title_only = true;
          }
        }
      }
      if (due && now() >= due) {
        due = 0;
        if (title_only) title_saved = now();
        save_layout(argv, argc, closes, now());
      }
    }
    close(fd);
    if (!stopped) poll(NULL, 0, 2000);
  }
  return 0;
}

/* ---------- pointer: zwlr_virtual_pointer_v1 of the hidden display ---------- */

typedef struct { int fd; uint32_t next; } Way;

static void msg(Buf *b, uint32_t id, uint32_t op, const uint32_t *a, size_t n) {
  uint32_t h[2] = {id, (uint32_t)(8 + n * 4) << 16 | op};
  put(b, (char *)h, 8);
  if (n) put(b, (const char *)a, n * 4);
}
static uint32_t ms(void) { struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t); return (uint32_t)((uint64_t)t.tv_sec * 1000 + (uint64_t)t.tv_nsec / 1000000); }
static void flush(Way *w, Buf *b) {
  if (!send_all(w->fd, b->s, b->n)) die("the hidden display closed the connection");
  b->n = 0;
}

/* Reads until callback id is done, or the time is over. With mgr, finds the pointer manager on the way. */
static bool await(Way *w, uint32_t id, double limit, uint32_t *mgr) {
  static const char want[] = "zwlr_virtual_pointer_manager_v1";
  Buf b = {0};
  double end = now() + limit;
  bool done = false;
  while (!done) {
    struct pollfd p = {w->fd, POLLIN, 0};
    double left = end - now();
    char t[8192];
    if (left <= 0 || poll(&p, 1, (int)(left * 1000) + 1) <= 0) break;
    ssize_t n = recv(w->fd, t, sizeof t, 0);
    if (n <= 0) break;
    put(&b, t, (size_t)n);
    size_t at_ = 0;
    uint32_t h[4];
    while (at_ + 8 <= b.n) {
      memcpy(h, b.s + at_, 8);
      size_t size = h[1] >> 16;
      if (size < 8 || at_ + size > b.n) break;
      if (h[0] == id && !(h[1] & 0xFFFF)) done = true;
      if (mgr && h[0] == 2 && !(h[1] & 0xFFFF) && size >= 16) {
        memcpy(h, b.s + at_, 16);
        size_t len = h[3], pad = (len + 3) & ~(size_t)3;
        if (len == sizeof want && 16 + pad + 4 <= size && !memcmp(b.s + at_ + 16, want, len)) { mgr[0] = h[2]; memcpy(&mgr[1], b.s + at_ + 16 + pad, 4); }
      }
      at_ += size;
    }
    memmove(b.s, b.s + at_, b.n - at_);
    b.n -= at_;
  }
  free(b.s);
  return done;
}
static void sync_(Way *w) {
  Buf b = {0};
  msg(&b, 1, 0, (uint32_t[]){w->next}, 1);
  flush(w, &b);
  await(w, w->next++, 0.25, NULL);
  free(b.s);
}

static Way pointer_open(void) {
  const char *rt = getenv("XDG_RUNTIME_DIR"), *wd = getenv("WAYLAND_DISPLAY");
  if (!wd || !*wd || ((!rt || !*rt) && *wd != '/')) die("XDG_RUNTIME_DIR and WAYLAND_DISPLAY must be set");
  char path[256];
  snprintf(path, sizeof path, "%s%s%s", *wd == '/' ? "" : rt, *wd == '/' ? "" : "/", wd);
  Way w = {dial(path, 2), 6};
  if (w.fd < 0) die("cannot reach the hidden display at %s: %s", path, strerror(errno));
  Buf b = {0};
  uint32_t mgr[2] = {0, 0};
  msg(&b, 1, 1, (uint32_t[]){2}, 1);  /* get_registry */
  msg(&b, 1, 0, (uint32_t[]){3}, 1);  /* sync */
  flush(&w, &b);
  await(&w, 3, 1.5, mgr);
  if (!mgr[1]) die("compositor does not advertise zwlr_virtual_pointer_manager_v1");
  uint32_t bind[12] = {mgr[0], 32};
  memcpy(&bind[2], "zwlr_virtual_pointer_manager_v1", 32);
  bind[10] = mgr[1] < 2 ? mgr[1] : 2;
  bind[11] = 4;
  msg(&b, 2, 0, bind, 12);
  msg(&b, 4, 0, (uint32_t[]){0, 5}, 2);  /* create_virtual_pointer on the only seat */
  flush(&w, &b);
  free(b.s);
  return w;
}

static void p_frame(Buf *b) { msg(b, 5, 4, NULL, 0); }
static void p_move(Buf *b, int x, int y, int w, int h) {
  msg(b, 5, 1, (uint32_t[]){ms(), (uint32_t)imax(0, x), (uint32_t)imax(0, y), (uint32_t)imax(1, w), (uint32_t)imax(1, h)}, 5);
  p_frame(b);
}
static void p_button(Buf *b, uint32_t code, bool down) { msg(b, 5, 2, (uint32_t[]){ms(), code, down}, 3); p_frame(b); }

static int cmd_pointer(int argc, char **argv) {
  int pos[4], npos = 0, w = 0, h = 0, steps = 12, x = -1, y = -1;
  uint32_t code = 0x110;
  bool twice = false;
  const char *sub = argc ? argv[0] : "";
  for (int i = 1; i < argc; i++) {
    const char *a = argv[i], *v = i + 1 < argc ? argv[i + 1] : NULL;
    int *to = !strcmp(a, "--width") ? &w : !strcmp(a, "--height") ? &h : !strcmp(a, "--steps") ? &steps : !strcmp(a, "--x") ? &x : !strcmp(a, "--y") ? &y : NULL;
    if (!strcmp(a, "--double")) { twice = true; continue; }
    if (!strcmp(a, "--button")) {
      if (!v || (strcmp(v, "left") && strcmp(v, "right") && strcmp(v, "middle"))) die("--button is left, right or middle");
      code = *v == 'l' ? 0x110 : *v == 'r' ? 0x111 : 0x112;
      i++;
      continue;
    }
    if (to) { if (!v) die("%s needs a number", a); a = v; i++; } else if (npos < 4) to = &pos[npos++]; else die("too many arguments");
    char *e;
    *to = (int)strtol(a, &e, 10);
    if (e == a || *e) die("not a number: %s", a);
  }
  static const struct { const char *name; int args; bool size; } subs[] = {{"keepalive", 0, 0}, {"move", 2, 1}, {"click", 2, 1}, {"scroll", 1, 0}, {"drag", 4, 1}};
  size_t k = 0;
  while (k < COUNT(subs) && strcmp(sub, subs[k].name)) k++;
  if (k == COUNT(subs) || npos != subs[k].args || (subs[k].size && (w <= 0 || h <= 0))) die("usage: pointer keepalive|move X Y|click X Y|scroll N|drag X1 Y1 X2 Y2 --width W --height H");
  if (w <= 0) w = 1920;
  if (h <= 0) h = 1080;
  Way p = pointer_open();
  Buf b = {0};
  if (k == 0) {
    signal(SIGTERM, SIG_DFL);
    sync_(&p);
    char t[512];
    struct timeval forever = {0, 0};
    setsockopt(p.fd, SOL_SOCKET, SO_RCVTIMEO, &forever, sizeof forever);
    while (recv(p.fd, t, sizeof t, 0) > 0) {}
    return 0;
  }
  if (k == 1) { p_move(&b, pos[0], pos[1], w, h); flush(&p, &b); }
  if (k == 2) {
    p_move(&b, imax(0, pos[0] - 1), pos[1], w, h);  /* so that the app sees the pointer come in before the press */
    p_move(&b, pos[0], pos[1], w, h);
    flush(&p, &b);
    sync_(&p);
    for (int i = 0; i <= twice; i++) {
      if (i) usleep(50000);
      p_button(&b, code, true);
      flush(&p, &b);
      usleep(25000);
      p_button(&b, code, false);
      flush(&p, &b);
      sync_(&p);
    }
    return 0;
  }
  if (k == 3) {
    if (x >= 0 && y >= 0) p_move(&b, x, y, w, h);
    int step = pos[0] > 0 ? 1 : -1;
    for (int i = abs(pos[0]); i > 0; i--) {
      msg(&b, 5, 5, (uint32_t[]){0}, 1);                                                 /* axis_source: wheel */
      msg(&b, 5, 7, (uint32_t[]){ms(), 0, (uint32_t)(15 * 256 * step), (uint32_t)step}, 4);  /* axis_discrete */
      p_frame(&b);
    }
    if (b.n) flush(&p, &b);
  }
  if (k == 4) {
    steps = imax(2, steps);
    p_move(&b, pos[0], pos[1], w, h);
    flush(&p, &b);
    sync_(&p);
    p_button(&b, code, true);
    flush(&p, &b);
    sync_(&p);
    for (int i = 1; i <= steps; i++) {
      p_move(&b, (int)nearbyint(pos[0] + (pos[2] - pos[0]) * ((double)i / steps)), (int)nearbyint(pos[1] + (pos[3] - pos[1]) * ((double)i / steps)), w, h);
      flush(&p, &b);
      usleep(16000);
    }
    p_button(&b, code, false);
    flush(&p, &b);
  }
  sync_(&p);
  return 0;
}

int main(int argc, char **argv) {
  static const struct { const char *name; int (*run)(int, char **); } cmds[] = {
      {"state", cmd_state}, {"windows", cmd_windows}, {"watch", cmd_watch}, {"pointer", cmd_pointer}};
  for (size_t i = 0; argc > 1 && i < COUNT(cmds); i++) if (!strcmp(argv[1], cmds[i].name)) return cmds[i].run(argc - 2, argv + 2);
  fputs("usage: oma-use-core state|windows|watch|pointer ... (see the top of src/oma-use-core.c)\n", stderr);
  return 2;
}
