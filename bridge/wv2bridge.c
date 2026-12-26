/*
 * Match3D Reborn - EmbeddedBrowserWebView.dll (Native Wayland Chromium Bridge)
 *
 * Implements the WebView2 COM subset used by Match3D.Native.dll (RebornSocialView43
 * and Library44) and forwards all operations over 127.0.0.1:47852 to the native
 * Linux Wayland Chromium host (m3dr_webview_host.py), driven over CDP.
 *
 * All paths are derived from this DLL's own location (or the
 * M3DR_WEBVIEW_LAUNCHER / M3DR_WEBVIEW_BRIDGE_LOG environment variables),
 * so the bridge can be installed anywhere.
 */

#define WIN32_LEAN_AND_MEAN
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <objbase.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define DEFAULT_HOST_PORT 47852
#define BRIDGE_PATH_LEN 1024
#define WM_WV2_EVENT (WM_APP + 0x43)
#define MAX_VIEWS 16

typedef struct { int64_t value; } EventRegistrationToken;

static HMODULE g_self_module = NULL;

/* ---------- Paths ---------- */
/*
 * Layout (see README): launch-host.sh and m3dr_webview_host.py live in the
 * bridge root directory, while this DLL lives in <root>/EBWebView/x64/ (the
 * layout the WebView2 loader expects). All paths are derived from this DLL's
 * own location, so the bridge can be installed anywhere. The environment
 * variables M3DR_WEBVIEW_LAUNCHER (absolute path to launch-host.sh) and
 * M3DR_WEBVIEW_BRIDGE_LOG (absolute log file path) override the defaults.
 */
static int file_exists_w(LPCWSTR path) {
    DWORD attr = GetFileAttributesW(path);
    return attr != INVALID_FILE_ATTRIBUTES && !(attr & FILE_ATTRIBUTE_DIRECTORY);
}

static void get_dll_dir_w(WCHAR *out, size_t cap) {
    DWORD n;
    out[0] = 0;
    if (!g_self_module) return;
    n = GetModuleFileNameW(g_self_module, out, (DWORD)cap);
    /* on failure or truncation the buffer may hold a partial path */
    if (n == 0 || n >= cap) { out[0] = 0; return; }
    WCHAR *slash = wcsrchr(out, L'\\');
    if (slash) *slash = 0;
}

/* Walk up from the DLL directory looking for launch-host.sh. */
static int find_launch_script_w(WCHAR *out, size_t cap) {
    const WCHAR *env_override = _wgetenv(L"M3DR_WEBVIEW_LAUNCHER");
    if (env_override && env_override[0]) {
        if (wcslen(env_override) >= cap) return 0;
        wcsncpy(out, env_override, cap - 1);
        out[cap - 1] = 0;
        if (out[0] == L'/') {
            /* Unix-style path: Wine's Z: drive is the Unix root */
            if (wcslen(out) + 2 >= cap) return 0;
            WCHAR tmp[BRIDGE_PATH_LEN + 8];
            int n = _snwprintf(tmp, sizeof(tmp) / sizeof(tmp[0]), L"Z:%ls", out);
            if (n < 0 || n >= (int)(sizeof(tmp) / sizeof(tmp[0]))) return 0;
            tmp[n] = 0;
            wcsncpy(out, tmp, cap - 1);
            out[cap - 1] = 0;
        }
        return file_exists_w(out);
    }
    WCHAR dir[BRIDGE_PATH_LEN];
    get_dll_dir_w(dir, sizeof(dir) / sizeof(dir[0]));
    if (!dir[0]) return 0;
    for (int up = 0; up <= 5; up++) {
        WCHAR cand[BRIDGE_PATH_LEN + 32];
        int n = _snwprintf(cand, sizeof(cand) / sizeof(cand[0]), L"%ls\\launch-host.sh", dir);
        if (n < 0 || n >= (int)(sizeof(cand) / sizeof(cand[0]))) return 0;
        cand[n] = 0;
        if (file_exists_w(cand)) {
            if (wcslen(cand) >= cap) return 0;
            wcsncpy(out, cand, cap - 1);
            out[cap - 1] = 0;
            return 1;
        }
        WCHAR *slash = wcsrchr(dir, L'\\');
        if (!slash) return 0;
        *slash = 0;
    }
    return 0;
}

/* "Z:\foo\bar" -> "/foo/bar": Wine maps the Z: drive to the Unix root, and
 * /bin/sh needs Unix paths. Handles the "\\?\" long-path prefix and a
 * lowercase drive letter; paths on other drives are left as-is (best
 * effort) — the bridge is expected to live under Z:. */
static void win_to_unix_inplace_w(WCHAR *p) {
    size_t i = 0;
    if (p[0] == L'\\' && p[1] == L'\\' && p[2] == L'?' && p[3] == L'\\') i = 4;
    if ((p[i] == L'Z' || p[i] == L'z') && p[i + 1] == L':' &&
        (p[i + 2] == L'\\' || p[i + 2] == L'/')) i += 2;
    {
        WCHAR *dst = p;
        WCHAR *src = p + i;
        for (; *src; src++) {
            *dst = (*src == L'\\') ? L'/' : *src;
            dst++;
        }
        *dst = 0;
    }
}

/* TCP port shared with the host (M3DR_WEBVIEW_PORT, default 47852). */
static int host_port(void) {
    static int cached = 0;
    if (cached) return cached;
    const WCHAR *env = _wgetenv(L"M3DR_WEBVIEW_PORT");
    int port = 0;
    if (env && env[0]) port = _wtoi(env);
    if (port <= 0 || port > 65535) port = DEFAULT_HOST_PORT;
    cached = port;
    return port;
}

/* ---------- Logging ---------- */
static CRITICAL_SECTION g_log_cs;
static FILE *g_log_fp = NULL;

static void open_bridge_log(void) {
    const WCHAR *env_log = _wgetenv(L"M3DR_WEBVIEW_BRIDGE_LOG");
    if (env_log && env_log[0]) {
        WCHAR wpath[BRIDGE_PATH_LEN + 8];
        const WCHAR *src = env_log;
        if (env_log[0] == L'/') {
            /* Unix-style path: prefix with the Z: drive (Wine's Unix root),
             * so the open does not depend on the current drive */
            if (wcslen(env_log) + 2 < sizeof(wpath) / sizeof(wpath[0])) {
                int n = _snwprintf(wpath, sizeof(wpath) / sizeof(wpath[0]), L"Z:%ls", env_log);
                if (n >= 0 && n < (int)(sizeof(wpath) / sizeof(wpath[0]))) {
                    wpath[n] = 0;
                    src = wpath;
                }
            }
        }
        g_log_fp = _wfopen(src, L"w");
        if (g_log_fp) return;
    }
    WCHAR dir[BRIDGE_PATH_LEN];
    WCHAR wpath[BRIDGE_PATH_LEN + 32];
    if (find_launch_script_w(dir, sizeof(dir) / sizeof(dir[0]))) {
        /* dirname of the launcher: accept both '\' and '/' separators */
        WCHAR *slash = wcsrchr(dir, L'\\');
        WCHAR *slash2 = wcsrchr(dir, L'/');
        if (slash2 && (!slash || slash2 > slash)) slash = slash2;
        if (slash) {
            *slash = 0;
            int n = _snwprintf(wpath, sizeof(wpath) / sizeof(wpath[0]), L"%ls\\bridge.log", dir);
            if (n >= 0 && n < (int)(sizeof(wpath) / sizeof(wpath[0]))) {
                g_log_fp = _wfopen(wpath, L"w");
                if (g_log_fp) return;
            }
        }
    }
    get_dll_dir_w(dir, sizeof(dir) / sizeof(dir[0]));
    if (dir[0]) {
        int n = _snwprintf(wpath, sizeof(wpath) / sizeof(wpath[0]), L"%ls\\bridge.log", dir);
        if (n >= 0 && n < (int)(sizeof(wpath) / sizeof(wpath[0]))) {
            g_log_fp = _wfopen(wpath, L"w");
            if (g_log_fp) return;
        }
    }
    DWORD n = GetTempPathW(BRIDGE_PATH_LEN - 32, wpath);
    /* GetTempPathW succeeds only for 0 < n < nBufferLength */
    if (n > 0 && n < BRIDGE_PATH_LEN - 32) {
        size_t len = wcslen(wpath);
        if (len == 0 || wpath[len - 1] != L'\\') {
            wpath[len] = L'\\';
            wpath[len + 1] = 0;
        }
        wcscat(wpath, L"m3dr-webview2.log");
        g_log_fp = _wfopen(wpath, L"w");
    }
}

static void wlog(const char *fmt, ...) {
    EnterCriticalSection(&g_log_cs);
    if (!g_log_fp) {
        open_bridge_log();
    }
    if (g_log_fp) {
        SYSTEMTIME st;
        GetLocalTime(&st);
        fprintf(g_log_fp, "%02d:%02d:%02d.%03d [tid=%lu] ",
                st.wHour, st.wMinute, st.wSecond, st.wMilliseconds,
                (unsigned long)GetCurrentThreadId());
        va_list ap;
        va_start(ap, fmt);
        vfprintf(g_log_fp, fmt, ap);
        va_end(ap);
        fputc('\n', g_log_fp);
        fflush(g_log_fp);
    }
    LeaveCriticalSection(&g_log_cs);
}

/* ---------- String helpers ---------- */
static char *wstr_to_utf8(LPCWSTR ws) {
    if (!ws) {
        char *empty = (char *)calloc(1, 1);
        return empty;
    }
    int len = WideCharToMultiByte(CP_UTF8, 0, ws, -1, NULL, 0, NULL, NULL);
    if (len <= 0) return (char *)calloc(1, 1);
    char *out = (char *)malloc((size_t)len);
    if (!out) return NULL;
    WideCharToMultiByte(CP_UTF8, 0, ws, -1, out, len, NULL, NULL);
    return out;
}

static LPWSTR utf8_to_cotask_wstr(const char *s) {
    if (!s) s = "";
    int wlen = MultiByteToWideChar(CP_UTF8, 0, s, -1, NULL, 0);
    if (wlen <= 0) wlen = 1;
    LPWSTR out = (LPWSTR)CoTaskMemAlloc((size_t)wlen * sizeof(WCHAR));
    if (!out) return NULL;
    MultiByteToWideChar(CP_UTF8, 0, s, -1, out, wlen);
    return out;
}

static char *json_escape(const char *s) {
    if (!s) s = "";
    size_t len = strlen(s);
    size_t cap = len * 6 + 16;
    char *out = (char *)malloc(cap);
    if (!out) return NULL;
    char *p = out;
    *p++ = '"';
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        switch (c) {
            case '"':  *p++ = '\\'; *p++ = '"';  break;
            case '\\': *p++ = '\\'; *p++ = '\\'; break;
            case '\b': *p++ = '\\'; *p++ = 'b';  break;
            case '\f': *p++ = '\\'; *p++ = 'f';  break;
            case '\n': *p++ = '\\'; *p++ = 'n';  break;
            case '\r': *p++ = '\\'; *p++ = 'r';  break;
            case '\t': *p++ = '\\'; *p++ = 't';  break;
            default:
                if (c < 0x20) {
                    p += sprintf(p, "\\u%04x", c);
                } else {
                    *p++ = (char)c;
                }
                break;
        }
    }
    *p++ = '"';
    *p = '\0';
    return out;
}

/* Minimal JSON string field extractor (handles \" \\ \n \r \t \uXXXX) */
static char *json_get_string(const char *json, const char *key) {
    char pat[128];
    snprintf(pat, sizeof(pat), "\"%s\"", key);
    const char *p = strstr(json, pat);
    if (!p) return NULL;
    p += strlen(pat);
    while (*p == ' ' || *p == ':' || *p == '\t') p++;
    if (*p != '"') return NULL;
    p++;
    size_t cap = strlen(p) + 16;
    char *out = (char *)malloc(cap);
    if (!out) return NULL;
    char *q = out;
    while (*p && *p != '"') {
        if (*p == '\\' && p[1]) {
            p++;
            switch (*p) {
                case '"':  *q++ = '"';  break;
                case '\\': *q++ = '\\'; break;
                case '/':  *q++ = '/';  break;
                case 'b':  *q++ = '\b'; break;
                case 'f':  *q++ = '\f'; break;
                case 'n':  *q++ = '\n'; break;
                case 'r':  *q++ = '\r'; break;
                case 't':  *q++ = '\t'; break;
                case 'u': {
                    unsigned int cp = 0;
                    if (sscanf(p + 1, "%4x", &cp) == 1) {
                        if (cp < 0x80) {
                            *q++ = (char)cp;
                        } else if (cp < 0x800) {
                            *q++ = (char)(0xC0 | (cp >> 6));
                            *q++ = (char)(0x80 | (cp & 0x3F));
                        } else {
                            *q++ = (char)(0xE0 | (cp >> 12));
                            *q++ = (char)(0x80 | ((cp >> 6) & 0x3F));
                            *q++ = (char)(0x80 | (cp & 0x3F));
                        }
                        p += 4;
                    }
                    break;
                }
                default: *q++ = *p; break;
            }
            p++;
        } else {
            *q++ = *p++;
        }
    }
    *q = '\0';
    return out;
}

static int json_get_int(const char *json, const char *key, int defval) {
    char pat[128];
    snprintf(pat, sizeof(pat), "\"%s\"", key);
    const char *p = strstr(json, pat);
    if (!p) return defval;
    p += strlen(pat);
    while (*p == ' ' || *p == ':' || *p == '\t') p++;
    return atoi(p);
}

static int json_get_bool(const char *json, const char *key, int defval) {
    char pat[128];
    snprintf(pat, sizeof(pat), "\"%s\"", key);
    const char *p = strstr(json, pat);
    if (!p) return defval;
    p += strlen(pat);
    while (*p == ' ' || *p == ':' || *p == '\t') p++;
    if (strncmp(p, "true", 4) == 0) return 1;
    if (strncmp(p, "false", 5) == 0) return 0;
    return defval;
}

/* ---------- Forward declarations ---------- */
typedef struct WV2Env WV2Env;
typedef struct WV2Controller WV2Controller;
typedef struct WV2Core WV2Core;
typedef struct WV2Settings WV2Settings;

/* Generic COM callback interface: Invoke(HRESULT, void*) or Invoke(void*, void*) */
typedef struct {
    HRESULT (STDMETHODCALLTYPE *QueryInterface)(void *, REFIID, void **);
    ULONG   (STDMETHODCALLTYPE *AddRef)(void *);
    ULONG   (STDMETHODCALLTYPE *Release)(void *);
    HRESULT (STDMETHODCALLTYPE *Invoke)(void *, void *, void *);
} GenericHandlerVtbl;

typedef struct {
    GenericHandlerVtbl *lpVtbl;
} GenericHandler;

typedef struct {
    HRESULT (STDMETHODCALLTYPE *QueryInterface)(void *, REFIID, void **);
    ULONG   (STDMETHODCALLTYPE *AddRef)(void *);
    ULONG   (STDMETHODCALLTYPE *Release)(void *);
    HRESULT (STDMETHODCALLTYPE *Invoke)(void *, HRESULT, void *);
} CompletedHandlerVtbl;

typedef struct {
    CompletedHandlerVtbl *lpVtbl;
} CompletedHandler;

/* ---------- Event Args COM objects ---------- */
typedef struct {
    void *lpVtbl;
    LONG ref;
    char *uri;
    BOOL cancel;
} NavStartingArgs;

typedef struct {
    void *lpVtbl;
    LONG ref;
    BOOL is_success;
    int error_status;
    uint64_t nav_id;
} NavCompletedArgs;

typedef struct {
    void *lpVtbl;
    LONG ref;
    char *uri;
    BOOL handled;
} NewWindowArgs;

typedef struct {
    void *lpVtbl;
    LONG ref;
    char *source;
    char *message;
} WebMessageArgs;

/* ---------- Core COM objects ---------- */
struct WV2Settings {
    void *lpVtbl;
    LONG ref;
};

struct WV2Core {
    void *lpVtbl;
    LONG ref;
    int view_id;
    WV2Controller *ctrl;
    WV2Settings *settings;
    char current_uri[1024];
    int64_t next_token;
    GenericHandler *nav_starting_cb;
    GenericHandler *nav_completed_cb;
    GenericHandler *web_message_cb;
    GenericHandler *new_window_cb;
    GenericHandler *web_resource_cb;
};

struct WV2Controller {
    void *lpVtbl;
    LONG ref;
    int view_id;
    HWND parent_hwnd;
    HWND msg_hwnd;
    BOOL is_visible;
    RECT bounds;
    WV2Core *core;
};

struct WV2Env {
    void *lpVtbl;
    LONG ref;
    char profile[512];
};

/* ---------- Global TCP bridge state ---------- */
static CRITICAL_SECTION g_net_cs;
static SOCKET g_sock = INVALID_SOCKET;
static HANDLE g_reader_thread = NULL;
static volatile LONG g_next_view_id = 0;
static WV2Controller *g_views[MAX_VIEWS];
static CRITICAL_SECTION g_views_cs;
static ATOM g_msg_class = 0;

typedef struct {
    int view_id;
    char *event_type;
    char *uri;
    char *source;
    char *message;
    BOOL success;
} BridgeEvent;

static void register_view(WV2Controller *c) {
    EnterCriticalSection(&g_views_cs);
    for (int i = 0; i < MAX_VIEWS; i++) {
        if (!g_views[i]) { g_views[i] = c; break; }
    }
    LeaveCriticalSection(&g_views_cs);
}

static void unregister_view(WV2Controller *c) {
    EnterCriticalSection(&g_views_cs);
    for (int i = 0; i < MAX_VIEWS; i++) {
        if (g_views[i] == c) { g_views[i] = NULL; break; }
    }
    LeaveCriticalSection(&g_views_cs);
}

static WV2Controller *find_view(int view_id) {
    WV2Controller *res = NULL;
    EnterCriticalSection(&g_views_cs);
    for (int i = 0; i < MAX_VIEWS; i++) {
        if (g_views[i] && g_views[i]->view_id == view_id) {
            res = g_views[i];
            break;
        }
    }
    LeaveCriticalSection(&g_views_cs);
    return res;
}

/* ---------- Host process launcher & TCP client ---------- */
static SOCKET try_connect_host(void) {
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (s == INVALID_SOCKET) return INVALID_SOCKET;
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((u_short)host_port());
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    if (connect(s, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        closesocket(s);
        return INVALID_SOCKET;
    }
    return s;
}

static void launch_host_process(void) {
    WCHAR launcher[BRIDGE_PATH_LEN];
    if (!find_launch_script_w(launcher, sizeof(launcher) / sizeof(launcher[0]))) {
        wlog("ERROR: launch-host.sh not found near this DLL; set M3DR_WEBVIEW_LAUNCHER to its absolute path");
        return;
    }
    /* win_to_unix_inplace_w also strips a "Z:/" prefix, so the Unix-style
     * form produced by find_launch_script_w for M3DR_WEBVIEW_LAUNCHER is
     * handled here as well */
    win_to_unix_inplace_w(launcher);
    WCHAR cmd[BRIDGE_PATH_LEN + 64];
    int n = _snwprintf(cmd, sizeof(cmd) / sizeof(cmd[0]), L"Z:\\bin\\sh \"%ls\"", launcher);
    if (n < 0 || n >= (int)(sizeof(cmd) / sizeof(cmd[0]))) {
        wlog("ERROR: launcher path too long: %ls", launcher);
        return;
    }
    cmd[n] = 0;
    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof(si));
    memset(&pi, 0, sizeof(pi));
    si.cb = sizeof(si);
    wlog("Launching Wayland host: %ls", cmd);
    if (CreateProcessW(NULL, cmd, NULL, NULL, FALSE,
                       CREATE_NO_WINDOW | DETACHED_PROCESS,
                       NULL, NULL, &si, &pi)) {
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        wlog("Host process started pid=%lu", (unsigned long)pi.dwProcessId);
    } else {
        wlog("CreateProcessW failed err=%lu", (unsigned long)GetLastError());
    }
}

static DWORD WINAPI tcp_reader_proc(LPVOID param) {
    (void)param;
    size_t cap = 65536;
    char *buf = (char *)malloc(cap);
    size_t len = 0;
    if (!buf) return 0;

    for (;;) {
        SOCKET s;
        EnterCriticalSection(&g_net_cs);
        s = g_sock;
        LeaveCriticalSection(&g_net_cs);
        if (s == INVALID_SOCKET) break;

        if (len + 4096 >= cap) {
            cap *= 2;
            char *nb = (char *)realloc(buf, cap);
            if (!nb) break;
            buf = nb;
        }
        int n = recv(s, buf + len, (int)(cap - len - 1), 0);
        if (n <= 0) {
            wlog("Host TCP disconnected (n=%d)", n);
            EnterCriticalSection(&g_net_cs);
            if (g_sock == s) {
                closesocket(g_sock);
                g_sock = INVALID_SOCKET;
            }
            LeaveCriticalSection(&g_net_cs);
            break;
        }
        len += (size_t)n;
        buf[len] = '\0';

        char *nl;
        while ((nl = strchr(buf, '\n')) != NULL) {
            *nl = '\0';
            if (buf[0]) {
                char *ev_type = json_get_string(buf, "event");
                int vid = json_get_int(buf, "id", 0);
                if (ev_type && strcmp(ev_type, "pong") != 0) {
                    WV2Controller *ctrl = find_view(vid);
                    if (ctrl && ctrl->msg_hwnd) {
                        BridgeEvent *ev = (BridgeEvent *)calloc(1, sizeof(BridgeEvent));
                        if (ev) {
                            ev->view_id = vid;
                            ev->event_type = ev_type;
                            ev->uri = json_get_string(buf, "uri");
                            ev->source = json_get_string(buf, "source");
                            ev->message = json_get_string(buf, "message");
                            ev->success = json_get_bool(buf, "success", 1);
                            ev_type = NULL; /* ownership transferred */
                            PostMessageW(ctrl->msg_hwnd, WM_WV2_EVENT, 0, (LPARAM)ev);
                        }
                    }
                }
                free(ev_type);
            }
            size_t rem = len - (size_t)((nl + 1) - buf);
            memmove(buf, nl + 1, rem);
            len = rem;
            buf[len] = '\0';
        }
    }
    free(buf);
    return 0;
}

static BOOL ensure_host_connected(void) {
    EnterCriticalSection(&g_net_cs);
    if (g_sock != INVALID_SOCKET) {
        LeaveCriticalSection(&g_net_cs);
        return TRUE;
    }

    WSADATA wsa;
    WSAStartup(MAKEWORD(2, 2), &wsa);

    SOCKET s = try_connect_host();
    if (s == INVALID_SOCKET) {
        launch_host_process();
        for (int i = 0; i < 50; i++) {
            Sleep(100);
            s = try_connect_host();
            if (s != INVALID_SOCKET) break;
        }
    }

    if (s == INVALID_SOCKET) {
        wlog("ERROR: Could not connect to Wayland host on 127.0.0.1:%d", host_port());
        LeaveCriticalSection(&g_net_cs);
        return FALSE;
    }

    g_sock = s;
    g_reader_thread = CreateThread(NULL, 0, tcp_reader_proc, NULL, 0, NULL);
    if (g_reader_thread) CloseHandle(g_reader_thread);
    wlog("Connected to Wayland host on 127.0.0.1:%d", host_port());
    LeaveCriticalSection(&g_net_cs);
    return TRUE;
}

static void send_json_line(const char *json) {
    if (!ensure_host_connected()) return;
    size_t len = strlen(json);
    char *line = (char *)malloc(len + 2);
    if (!line) return;
    memcpy(line, json, len);
    line[len] = '\n';
    line[len + 1] = '\0';

    EnterCriticalSection(&g_net_cs);
    if (g_sock != INVALID_SOCKET) {
        const char *p = line;
        size_t left = len + 1;
        while (left > 0) {
            int sent = send(g_sock, p, (int)left, 0);
            if (sent <= 0) break;
            p += sent;
            left -= (size_t)sent;
        }
    }
    LeaveCriticalSection(&g_net_cs);
    free(line);
}

/* ---------- Generic stub returning S_OK ---------- */
static HRESULT STDMETHODCALLTYPE stub_ok(void *self) { (void)self; return S_OK; }

/* ---------- Event Args Implementations ---------- */
static HRESULT STDMETHODCALLTYPE navstart_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((NavStartingArgs *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE navstart_addref(void *self) { return (ULONG)InterlockedIncrement(&((NavStartingArgs *)self)->ref); }
static ULONG STDMETHODCALLTYPE navstart_release(void *self) {
    NavStartingArgs *a = (NavStartingArgs *)self;
    ULONG r = (ULONG)InterlockedDecrement(&a->ref);
    if (r == 0) { free(a->uri); free(a); }
    return r;
}
static HRESULT STDMETHODCALLTYPE navstart_get_uri(void *self, LPWSTR *uri) {
    if (!uri) return E_POINTER;
    *uri = utf8_to_cotask_wstr(((NavStartingArgs *)self)->uri);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE navstart_get_bool_false(void *self, BOOL *out) { (void)self; if (out) *out = FALSE; return S_OK; }
static HRESULT STDMETHODCALLTYPE navstart_get_cancel(void *self, BOOL *out) { if (out) *out = ((NavStartingArgs *)self)->cancel; return S_OK; }
static HRESULT STDMETHODCALLTYPE navstart_put_cancel(void *self, BOOL val) { ((NavStartingArgs *)self)->cancel = val; return S_OK; }
static void *g_navstart_vtbl[] = {
    navstart_qi, navstart_addref, navstart_release,
    navstart_get_uri,             /* +0x18 get_Uri */
    navstart_get_bool_false,      /* +0x20 get_IsUserInitiated */
    navstart_get_bool_false,      /* +0x28 get_IsRedirected */
    stub_ok,                      /* +0x30 get_RequestHeaders */
    navstart_get_cancel,          /* +0x38 get_Cancel */
    navstart_put_cancel,          /* +0x40 put_Cancel */
    stub_ok                       /* +0x48 get_NavigationId */
};

static HRESULT STDMETHODCALLTYPE navcomp_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((NavCompletedArgs *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE navcomp_addref(void *self) { return (ULONG)InterlockedIncrement(&((NavCompletedArgs *)self)->ref); }
static ULONG STDMETHODCALLTYPE navcomp_release(void *self) {
    NavCompletedArgs *a = (NavCompletedArgs *)self;
    ULONG r = (ULONG)InterlockedDecrement(&a->ref);
    if (r == 0) free(a);
    return r;
}
static HRESULT STDMETHODCALLTYPE navcomp_get_issuccess(void *self, BOOL *out) { if (out) *out = ((NavCompletedArgs *)self)->is_success; return S_OK; }
static HRESULT STDMETHODCALLTYPE navcomp_get_err(void *self, int *out) { if (out) *out = ((NavCompletedArgs *)self)->error_status; return S_OK; }
static HRESULT STDMETHODCALLTYPE navcomp_get_id(void *self, uint64_t *out) { if (out) *out = ((NavCompletedArgs *)self)->nav_id; return S_OK; }
static void *g_navcomp_vtbl[] = {
    navcomp_qi, navcomp_addref, navcomp_release,
    navcomp_get_issuccess,        /* +0x18 get_IsSuccess */
    navcomp_get_err,              /* +0x20 get_WebErrorStatus */
    navcomp_get_id                /* +0x28 get_NavigationId */
};

static HRESULT STDMETHODCALLTYPE newwin_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((NewWindowArgs *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE newwin_addref(void *self) { return (ULONG)InterlockedIncrement(&((NewWindowArgs *)self)->ref); }
static ULONG STDMETHODCALLTYPE newwin_release(void *self) {
    NewWindowArgs *a = (NewWindowArgs *)self;
    ULONG r = (ULONG)InterlockedDecrement(&a->ref);
    if (r == 0) { free(a->uri); free(a); }
    return r;
}
static HRESULT STDMETHODCALLTYPE newwin_get_uri(void *self, LPWSTR *uri) {
    if (!uri) return E_POINTER;
    *uri = utf8_to_cotask_wstr(((NewWindowArgs *)self)->uri);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE newwin_put_handled(void *self, BOOL val) { ((NewWindowArgs *)self)->handled = val; return S_OK; }
static HRESULT STDMETHODCALLTYPE newwin_get_handled(void *self, BOOL *out) { if (out) *out = ((NewWindowArgs *)self)->handled; return S_OK; }
static void *g_newwin_vtbl[] = {
    newwin_qi, newwin_addref, newwin_release,
    newwin_get_uri,               /* +0x18 get_Uri */
    stub_ok,                      /* +0x20 put_NewWindow */
    stub_ok,                      /* +0x28 get_NewWindow */
    newwin_put_handled,           /* +0x30 put_Handled */
    newwin_get_handled,           /* +0x38 get_Handled */
    stub_ok, stub_ok
};

static HRESULT STDMETHODCALLTYPE webmsg_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((WebMessageArgs *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE webmsg_addref(void *self) { return (ULONG)InterlockedIncrement(&((WebMessageArgs *)self)->ref); }
static ULONG STDMETHODCALLTYPE webmsg_release(void *self) {
    WebMessageArgs *a = (WebMessageArgs *)self;
    ULONG r = (ULONG)InterlockedDecrement(&a->ref);
    if (r == 0) { free(a->source); free(a->message); free(a); }
    return r;
}
static HRESULT STDMETHODCALLTYPE webmsg_get_source(void *self, LPWSTR *out) {
    if (!out) return E_POINTER;
    *out = utf8_to_cotask_wstr(((WebMessageArgs *)self)->source);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE webmsg_get_json(void *self, LPWSTR *out) {
    if (!out) return E_POINTER;
    char *esc = json_escape(((WebMessageArgs *)self)->message);
    *out = utf8_to_cotask_wstr(esc ? esc : "\"\"");
    free(esc);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE webmsg_try_str(void *self, LPWSTR *out) {
    if (!out) return E_POINTER;
    *out = utf8_to_cotask_wstr(((WebMessageArgs *)self)->message);
    return S_OK;
}
static void *g_webmsg_vtbl[] = {
    webmsg_qi, webmsg_addref, webmsg_release,
    webmsg_get_source,            /* +0x18 get_Source */
    webmsg_get_json,              /* +0x20 get_WebMessageAsJson */
    webmsg_try_str                /* +0x28 TryGetWebMessageAsString */
};

/* ---------- ICoreWebView2Settings ---------- */
static HRESULT STDMETHODCALLTYPE settings_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((WV2Settings *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE settings_addref(void *self) { return (ULONG)InterlockedIncrement(&((WV2Settings *)self)->ref); }
static ULONG STDMETHODCALLTYPE settings_release(void *self) {
    WV2Settings *s = (WV2Settings *)self;
    ULONG r = (ULONG)InterlockedDecrement(&s->ref);
    if (r == 0) free(s);
    return r;
}
static HRESULT STDMETHODCALLTYPE settings_get_bool(void *self, BOOL *out) { (void)self; if (out) *out = TRUE; return S_OK; }
static HRESULT STDMETHODCALLTYPE settings_put_bool(void *self, BOOL val) { (void)self; (void)val; return S_OK; }
static void *g_settings_vtbl[] = {
    settings_qi, settings_addref, settings_release,
    settings_get_bool, settings_put_bool, /* IsScriptEnabled */
    settings_get_bool, settings_put_bool, /* IsWebMessageEnabled */
    settings_get_bool, settings_put_bool, /* AreDefaultScriptDialogsEnabled */
    settings_get_bool, settings_put_bool, /* IsStatusBarEnabled */
    settings_get_bool, settings_put_bool, /* AreDevToolsEnabled */
    settings_get_bool, settings_put_bool, /* AreDefaultContextMenusEnabled (+0x60 put) */
    settings_get_bool, settings_put_bool, /* AreHostObjectsAllowed (+0x70 put) */
    settings_get_bool, settings_put_bool, /* IsZoomControlEnabled (+0x80 put) */
    settings_get_bool, settings_put_bool, /* IsBuiltInErrorPageEnabled (+0x90 put) */
    settings_get_bool, settings_put_bool,
    settings_get_bool, settings_put_bool,
    settings_get_bool, settings_put_bool
};

/* ---------- ICoreWebView2 ---------- */
static HRESULT STDMETHODCALLTYPE core_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((WV2Core *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE core_addref(void *self) { return (ULONG)InterlockedIncrement(&((WV2Core *)self)->ref); }
static ULONG STDMETHODCALLTYPE core_release(void *self) {
    WV2Core *c = (WV2Core *)self;
    ULONG r = (ULONG)InterlockedDecrement(&c->ref);
    if (r == 0) {
        if (c->nav_starting_cb) c->nav_starting_cb->lpVtbl->Release(c->nav_starting_cb);
        if (c->nav_completed_cb) c->nav_completed_cb->lpVtbl->Release(c->nav_completed_cb);
        if (c->web_message_cb) c->web_message_cb->lpVtbl->Release(c->web_message_cb);
        if (c->new_window_cb) c->new_window_cb->lpVtbl->Release(c->new_window_cb);
        if (c->web_resource_cb) c->web_resource_cb->lpVtbl->Release(c->web_resource_cb);
        if (c->settings) settings_release(c->settings);
        free(c);
    }
    return r;
}
static HRESULT STDMETHODCALLTYPE core_get_settings(void *self, void **out) {
    WV2Core *c = (WV2Core *)self;
    if (!out) return E_POINTER;
    settings_addref(c->settings);
    *out = c->settings;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_get_source(void *self, LPWSTR *out) {
    WV2Core *c = (WV2Core *)self;
    if (!out) return E_POINTER;
    *out = utf8_to_cotask_wstr(c->current_uri);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_navigate(void *self, LPCWSTR uri) {
    WV2Core *c = (WV2Core *)self;
    char *u8 = wstr_to_utf8(uri);
    snprintf(c->current_uri, sizeof(c->current_uri), "%s", u8 ? u8 : "");
    char *esc = json_escape(u8);
    char *msg = (char *)malloc(strlen(esc) + 128);
    sprintf(msg, "{\"cmd\":\"navigate\",\"id\":%d,\"url\":%s}", c->view_id, esc);
    wlog("Core[%d]::Navigate(%s)", c->view_id, u8 ? u8 : "");
    send_json_line(msg);
    free(msg); free(esc); free(u8);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_nav_starting(void *self, GenericHandler *h, EventRegistrationToken *tok) {
    WV2Core *c = (WV2Core *)self;
    if (c->nav_starting_cb) c->nav_starting_cb->lpVtbl->Release(c->nav_starting_cb);
    c->nav_starting_cb = h;
    if (h) h->lpVtbl->AddRef(h);
    if (tok) tok->value = ++c->next_token;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_remove_nav_starting(void *self, EventRegistrationToken tok) {
    (void)tok; WV2Core *c = (WV2Core *)self;
    if (c->nav_starting_cb) { c->nav_starting_cb->lpVtbl->Release(c->nav_starting_cb); c->nav_starting_cb = NULL; }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_nav_completed(void *self, GenericHandler *h, EventRegistrationToken *tok) {
    WV2Core *c = (WV2Core *)self;
    if (c->nav_completed_cb) c->nav_completed_cb->lpVtbl->Release(c->nav_completed_cb);
    c->nav_completed_cb = h;
    if (h) h->lpVtbl->AddRef(h);
    if (tok) tok->value = ++c->next_token;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_remove_nav_completed(void *self, EventRegistrationToken tok) {
    (void)tok; WV2Core *c = (WV2Core *)self;
    if (c->nav_completed_cb) { c->nav_completed_cb->lpVtbl->Release(c->nav_completed_cb); c->nav_completed_cb = NULL; }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_script_doc_created(void *self, LPCWSTR js, CompletedHandler *handler) {
    WV2Core *c = (WV2Core *)self;
    char *u8 = wstr_to_utf8(js);
    char *esc = json_escape(u8);
    char *msg = (char *)malloc(strlen(esc) + 128);
    sprintf(msg, "{\"cmd\":\"add_init_script\",\"id\":%d,\"script\":%s}", c->view_id, esc);
    wlog("Core[%d]::AddScriptToExecuteOnDocumentCreated(len=%zu)", c->view_id, u8 ? strlen(u8) : 0);
    send_json_line(msg);
    free(msg); free(esc); free(u8);
    if (handler) {
        handler->lpVtbl->AddRef(handler);
        handler->lpVtbl->Invoke(handler, S_OK, (void *)L"1");
        handler->lpVtbl->Release(handler);
    }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_execute_script(void *self, LPCWSTR js, CompletedHandler *handler) {
    WV2Core *c = (WV2Core *)self;
    char *u8 = wstr_to_utf8(js);
    char *esc = json_escape(u8);
    char *msg = (char *)malloc(strlen(esc) + 128);
    sprintf(msg, "{\"cmd\":\"exec_script\",\"id\":%d,\"script\":%s}", c->view_id, esc);
    wlog("Core[%d]::ExecuteScript(len=%zu)", c->view_id, u8 ? strlen(u8) : 0);
    send_json_line(msg);
    free(msg); free(esc); free(u8);
    if (handler) {
        handler->lpVtbl->AddRef(handler);
        handler->lpVtbl->Invoke(handler, S_OK, (void *)L"null");
        handler->lpVtbl->Release(handler);
    }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_post_msg_json(void *self, LPCWSTR json_msg) {
    WV2Core *c = (WV2Core *)self;
    char *u8 = wstr_to_utf8(json_msg);
    char *esc = json_escape(u8);
    char *msg = (char *)malloc(strlen(esc) + 128);
    sprintf(msg, "{\"cmd\":\"post_message\",\"id\":%d,\"is_json\":true,\"message\":%s}", c->view_id, esc);
    send_json_line(msg);
    free(msg); free(esc); free(u8);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_post_msg_str(void *self, LPCWSTR str_msg) {
    WV2Core *c = (WV2Core *)self;
    char *u8 = wstr_to_utf8(str_msg);
    char *esc = json_escape(u8);
    char *msg = (char *)malloc(strlen(esc) + 128);
    sprintf(msg, "{\"cmd\":\"post_message\",\"id\":%d,\"is_json\":false,\"message\":%s}", c->view_id, esc);
    wlog("Core[%d]::PostWebMessageAsString(%s)", c->view_id, u8 ? u8 : "");
    send_json_line(msg);
    free(msg); free(esc); free(u8);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_web_msg(void *self, GenericHandler *h, EventRegistrationToken *tok) {
    WV2Core *c = (WV2Core *)self;
    if (c->web_message_cb) c->web_message_cb->lpVtbl->Release(c->web_message_cb);
    c->web_message_cb = h;
    if (h) h->lpVtbl->AddRef(h);
    if (tok) tok->value = ++c->next_token;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_remove_web_msg(void *self, EventRegistrationToken tok) {
    (void)tok; WV2Core *c = (WV2Core *)self;
    if (c->web_message_cb) { c->web_message_cb->lpVtbl->Release(c->web_message_cb); c->web_message_cb = NULL; }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_new_window(void *self, GenericHandler *h, EventRegistrationToken *tok) {
    WV2Core *c = (WV2Core *)self;
    if (c->new_window_cb) c->new_window_cb->lpVtbl->Release(c->new_window_cb);
    c->new_window_cb = h;
    if (h) h->lpVtbl->AddRef(h);
    if (tok) tok->value = ++c->next_token;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_remove_new_window(void *self, EventRegistrationToken tok) {
    (void)tok; WV2Core *c = (WV2Core *)self;
    if (c->new_window_cb) { c->new_window_cb->lpVtbl->Release(c->new_window_cb); c->new_window_cb = NULL; }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_web_res(void *self, GenericHandler *h, EventRegistrationToken *tok) {
    WV2Core *c = (WV2Core *)self;
    if (c->web_resource_cb) c->web_resource_cb->lpVtbl->Release(c->web_resource_cb);
    c->web_resource_cb = h;
    if (h) h->lpVtbl->AddRef(h);
    if (tok) tok->value = ++c->next_token;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_remove_web_res(void *self, EventRegistrationToken tok) {
    (void)tok; WV2Core *c = (WV2Core *)self;
    if (c->web_resource_cb) { c->web_resource_cb->lpVtbl->Release(c->web_resource_cb); c->web_resource_cb = NULL; }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE core_add_web_res_filter(void *self, LPCWSTR uri, int ctx) {
    WV2Core *c = (WV2Core *)self;
    char *u8 = wstr_to_utf8(uri);
    wlog("Core[%d]::AddWebResourceRequestedFilter(%s, ctx=%d)", c->view_id, u8 ? u8 : "", ctx);
    free(u8);
    return S_OK;
}

static void *g_core_vtbl[] = {
    core_qi,                      /* 0  +0x00 */
    core_addref,                  /* 1  +0x08 */
    core_release,                 /* 2  +0x10 */
    core_get_settings,            /* 3  +0x18 get_Settings */
    core_get_source,              /* 4  +0x20 get_Source */
    core_navigate,                /* 5  +0x28 Navigate */
    stub_ok,                      /* 6  +0x30 NavigateToString */
    core_add_nav_starting,        /* 7  +0x38 add_NavigationStarting */
    core_remove_nav_starting,     /* 8  +0x40 remove_NavigationStarting */
    stub_ok, stub_ok,             /* 9-10 ContentLoading */
    stub_ok, stub_ok,             /* 11-12 SourceChanged */
    stub_ok, stub_ok,             /* 13-14 HistoryChanged */
    core_add_nav_completed,       /* 15 +0x78 add_NavigationCompleted */
    core_remove_nav_completed,    /* 16 +0x80 remove_NavigationCompleted */
    stub_ok, stub_ok,             /* 17-18 FrameNavigationStarting */
    stub_ok, stub_ok,             /* 19-20 FrameNavigationCompleted */
    stub_ok, stub_ok,             /* 21-22 ScriptDialogOpening */
    stub_ok, stub_ok,             /* 23-24 PermissionRequested */
    stub_ok, stub_ok,             /* 25-26 ProcessFailed */
    core_add_script_doc_created,  /* 27 +0xd8 AddScriptToExecuteOnDocumentCreated */
    stub_ok,                      /* 28 +0xe0 RemoveScriptToExecuteOnDocumentCreated */
    core_execute_script,          /* 29 +0xe8 ExecuteScript */
    stub_ok,                      /* 30 +0xf0 CapturePreview */
    stub_ok,                      /* 31 +0xf8 Reload */
    core_post_msg_json,           /* 32 +0x100 PostWebMessageAsJson */
    core_post_msg_str,            /* 33 +0x108 PostWebMessageAsString */
    core_add_web_msg,             /* 34 +0x110 add_WebMessageReceived */
    core_remove_web_msg,          /* 35 +0x118 remove_WebMessageReceived */
    stub_ok, stub_ok,             /* 36-37 CallDevToolsProtocolMethod / BrowserProcessId */
    stub_ok, stub_ok,             /* 38-39 CanGoBack / CanGoForward */
    stub_ok, stub_ok,             /* 40-41 GoBack / GoForward */
    stub_ok,                      /* 42 +0x150 GetDevToolsProtocolEventReceiver */
    stub_ok,                      /* 43 +0x158 Stop */
    core_add_new_window,          /* 44 +0x160 add_NewWindowRequested */
    core_remove_new_window,       /* 45 +0x168 remove_NewWindowRequested */
    stub_ok, stub_ok,             /* 46-47 DocumentTitleChanged */
    stub_ok,                      /* 48 +0x180 get_DocumentTitle */
    stub_ok, stub_ok,             /* 49-50 AddHostObjectToScript / RemoveHostObjectFromScript */
    stub_ok,                      /* 51 +0x198 OpenDevToolsWindow */
    stub_ok, stub_ok,             /* 52-53 ContainsFullScreenElementChanged */
    stub_ok,                      /* 54 +0x1b0 get_ContainsFullScreenElement */
    core_add_web_res,             /* 55 +0x1b8 add_WebResourceRequested */
    core_remove_web_res,          /* 56 +0x1c0 remove_WebResourceRequested */
    core_add_web_res_filter,      /* 57 +0x1c8 AddWebResourceRequestedFilter */
    stub_ok,                      /* 58 +0x1d0 RemoveWebResourceRequestedFilter */
    stub_ok, stub_ok,             /* 59-60 WindowCloseRequested */
    stub_ok, stub_ok, stub_ok, stub_ok
};

/* ---------- UI-thread message window for marshaling events ---------- */
static LRESULT CALLBACK msg_wnd_proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == WM_WV2_EVENT) {
        BridgeEvent *ev = (BridgeEvent *)lp;
        if (ev) {
            WV2Controller *ctrl = find_view(ev->view_id);
            if (ctrl && ctrl->core) {
                WV2Core *c = ctrl->core;
                if (strcmp(ev->event_type, "web_message") == 0 && c->web_message_cb) {
                    WebMessageArgs *a = (WebMessageArgs *)calloc(1, sizeof(WebMessageArgs));
                    a->lpVtbl = g_webmsg_vtbl;
                    a->ref = 1;
                    a->source = strdup(ev->source ? ev->source : c->current_uri);
                    a->message = strdup(ev->message ? ev->message : "");
                    wlog("Dispatch WebMessage[%d]: %s", ev->view_id, a->message);
                    c->web_message_cb->lpVtbl->Invoke(c->web_message_cb, c, a);
                    webmsg_release(a);
                } else if (strcmp(ev->event_type, "nav_starting") == 0 && c->nav_starting_cb) {
                    if (ev->uri && ev->uri[0]) snprintf(c->current_uri, sizeof(c->current_uri), "%s", ev->uri);
                    NavStartingArgs *a = (NavStartingArgs *)calloc(1, sizeof(NavStartingArgs));
                    a->lpVtbl = g_navstart_vtbl;
                    a->ref = 1;
                    a->uri = strdup(ev->uri ? ev->uri : c->current_uri);
                    c->nav_starting_cb->lpVtbl->Invoke(c->nav_starting_cb, c, a);
                    navstart_release(a);
                } else if (strcmp(ev->event_type, "nav_completed") == 0 && c->nav_completed_cb) {
                    if (ev->uri && ev->uri[0]) snprintf(c->current_uri, sizeof(c->current_uri), "%s", ev->uri);
                    NavCompletedArgs *a = (NavCompletedArgs *)calloc(1, sizeof(NavCompletedArgs));
                    a->lpVtbl = g_navcomp_vtbl;
                    a->ref = 1;
                    a->is_success = ev->success;
                    a->error_status = ev->success ? 0 : 1;
                    a->nav_id = 1;
                    c->nav_completed_cb->lpVtbl->Invoke(c->nav_completed_cb, c, a);
                    navcomp_release(a);
                } else if (strcmp(ev->event_type, "new_window") == 0 && c->new_window_cb) {
                    NewWindowArgs *a = (NewWindowArgs *)calloc(1, sizeof(NewWindowArgs));
                    a->lpVtbl = g_newwin_vtbl;
                    a->ref = 1;
                    a->uri = strdup(ev->uri ? ev->uri : "");
                    c->new_window_cb->lpVtbl->Invoke(c->new_window_cb, c, a);
                    newwin_release(a);
                }
            }
            free(ev->event_type);
            free(ev->uri);
            free(ev->source);
            free(ev->message);
            free(ev);
        }
        return 0;
    }
    return DefWindowProcW(hwnd, msg, wp, lp);
}

/* ---------- ICoreWebView2Controller ---------- */
static HRESULT STDMETHODCALLTYPE ctrl_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((WV2Controller *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE ctrl_addref(void *self) { return (ULONG)InterlockedIncrement(&((WV2Controller *)self)->ref); }
static ULONG STDMETHODCALLTYPE ctrl_release(void *self) {
    WV2Controller *c = (WV2Controller *)self;
    ULONG r = (ULONG)InterlockedDecrement(&c->ref);
    if (r == 0) {
        unregister_view(c);
        if (c->msg_hwnd) DestroyWindow(c->msg_hwnd);
        if (c->core) core_release(c->core);
        free(c);
    }
    return r;
}
static HRESULT STDMETHODCALLTYPE ctrl_get_visible(void *self, BOOL *out) {
    if (out) *out = ((WV2Controller *)self)->is_visible;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE ctrl_put_visible(void *self, BOOL vis) {
    WV2Controller *c = (WV2Controller *)self;
    c->is_visible = vis;
    char msg[128];
    snprintf(msg, sizeof(msg), "{\"cmd\":\"set_visible\",\"id\":%d,\"visible\":%s}",
             c->view_id, vis ? "true" : "false");
    wlog("Ctrl[%d]::put_IsVisible(%d)", c->view_id, (int)vis);
    send_json_line(msg);
    /* Hide the empty Wine placeholder HWND so no blank white box lingers behind Wayland window */
    if (c->parent_hwnd && IsWindow(c->parent_hwnd)) {
        ShowWindow(c->parent_hwnd, SW_HIDE);
    }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE ctrl_get_bounds(void *self, RECT *out) {
    if (out) *out = ((WV2Controller *)self)->bounds;
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE ctrl_put_bounds(void *self, RECT bounds) {
    WV2Controller *c = (WV2Controller *)self;
    c->bounds = bounds;
    int w = bounds.right - bounds.left;
    int h = bounds.bottom - bounds.top;
    if (w >= 100 && h >= 100) {
        char msg[128];
        snprintf(msg, sizeof(msg), "{\"cmd\":\"set_bounds\",\"id\":%d,\"width\":%d,\"height\":%d}",
                 c->view_id, w, h);
        send_json_line(msg);
    }
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE ctrl_get_zoom(void *self, double *out) { (void)self; if (out) *out = 1.0; return S_OK; }
static HRESULT STDMETHODCALLTYPE ctrl_put_zoom(void *self, double z) { (void)self; (void)z; return S_OK; }
static HRESULT STDMETHODCALLTYPE ctrl_close(void *self) {
    WV2Controller *c = (WV2Controller *)self;
    char msg[128];
    snprintf(msg, sizeof(msg), "{\"cmd\":\"close\",\"id\":%d}", c->view_id);
    wlog("Ctrl[%d]::Close()", c->view_id);
    send_json_line(msg);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE ctrl_get_core(void *self, void **out) {
    WV2Controller *c = (WV2Controller *)self;
    if (!out) return E_POINTER;
    core_addref(c->core);
    *out = c->core;
    return S_OK;
}
static void *g_ctrl_vtbl[] = {
    ctrl_qi,                      /* 0  +0x00 */
    ctrl_addref,                  /* 1  +0x08 */
    ctrl_release,                 /* 2  +0x10 */
    ctrl_get_visible,             /* 3  +0x18 get_IsVisible */
    ctrl_put_visible,             /* 4  +0x20 put_IsVisible */
    ctrl_get_bounds,              /* 5  +0x28 get_Bounds */
    ctrl_put_bounds,              /* 6  +0x30 put_Bounds */
    ctrl_get_zoom,                /* 7  +0x38 get_ZoomFactor */
    ctrl_put_zoom,                /* 8  +0x40 put_ZoomFactor */
    stub_ok, stub_ok,             /* 9-10 ZoomFactorChanged */
    stub_ok,                      /* 11 +0x58 SetBoundsAndZoomFactor */
    stub_ok,                      /* 12 +0x60 MoveFocus */
    stub_ok, stub_ok,             /* 13-14 MoveFocusRequested */
    stub_ok, stub_ok,             /* 15-16 GotFocus */
    stub_ok, stub_ok,             /* 17-18 LostFocus */
    stub_ok, stub_ok,             /* 19-20 AcceleratorKeyPressed */
    stub_ok, stub_ok,             /* 21-22 ParentWindow */
    stub_ok,                      /* 23 +0xb8 NotifyParentWindowPositionChanged */
    ctrl_close,                   /* 24 +0xc0 Close */
    ctrl_get_core,                /* 25 +0xc8 get_CoreWebView2 */
    stub_ok, stub_ok, stub_ok, stub_ok
};

/* ---------- ICoreWebView2Environment ---------- */
static HRESULT STDMETHODCALLTYPE env_qi(void *self, REFIID riid, void **ppv) {
    (void)riid; if (!ppv) return E_POINTER; *ppv = self;
    InterlockedIncrement(&((WV2Env *)self)->ref); return S_OK;
}
static ULONG STDMETHODCALLTYPE env_addref(void *self) { return (ULONG)InterlockedIncrement(&((WV2Env *)self)->ref); }
static ULONG STDMETHODCALLTYPE env_release(void *self) {
    WV2Env *e = (WV2Env *)self;
    ULONG r = (ULONG)InterlockedDecrement(&e->ref);
    if (r == 0) free(e);
    return r;
}
static HRESULT STDMETHODCALLTYPE env_create_ctrl(void *self, HWND parent, CompletedHandler *handler) {
    WV2Env *e = (WV2Env *)self;
    int vid = (int)InterlockedIncrement(&g_next_view_id);

    WV2Settings *st = (WV2Settings *)calloc(1, sizeof(WV2Settings));
    st->lpVtbl = g_settings_vtbl;
    st->ref = 1;

    WV2Core *core = (WV2Core *)calloc(1, sizeof(WV2Core));
    core->lpVtbl = g_core_vtbl;
    core->ref = 1;
    core->view_id = vid;
    core->settings = st;

    WV2Controller *ctrl = (WV2Controller *)calloc(1, sizeof(WV2Controller));
    ctrl->lpVtbl = g_ctrl_vtbl;
    ctrl->ref = 1;
    ctrl->view_id = vid;
    ctrl->parent_hwnd = parent;
    ctrl->core = core;
    core->ctrl = ctrl;

    if (!g_msg_class) {
        WNDCLASSW wc;
        memset(&wc, 0, sizeof(wc));
        wc.lpfnWndProc = msg_wnd_proc;
        wc.hInstance = g_self_module;
        wc.lpszClassName = L"M3DR_WV2_MSG_CLASS";
        g_msg_class = RegisterClassW(&wc);
    }
    ctrl->msg_hwnd = CreateWindowExW(0, L"M3DR_WV2_MSG_CLASS", L"", 0,
                                     0, 0, 0, 0, HWND_MESSAGE, NULL, g_self_module, NULL);

    RECT rc = {0, 0, 480, 820};
    if (parent && IsWindow(parent)) {
        GetClientRect(parent, &rc);
        ShowWindow(parent, SW_HIDE);
    }
    ctrl->bounds = rc;
    int w = (rc.right - rc.left >= 100) ? (rc.right - rc.left) : 480;
    int h = (rc.bottom - rc.top >= 100) ? (rc.bottom - rc.top) : 820;

    register_view(ctrl);

    char *esc_prof = json_escape(e->profile);
    char *msg = (char *)malloc(strlen(esc_prof) + 160);
    sprintf(msg, "{\"cmd\":\"create\",\"id\":%d,\"profile\":%s,\"width\":%d,\"height\":%d}",
            vid, esc_prof, w, h);
    wlog("Env::CreateCoreWebView2Controller id=%d profile=%s parent=%p size=%dx%d msg_hwnd=%p",
         vid, e->profile, (void *)parent, w, h, (void *)ctrl->msg_hwnd);
    send_json_line(msg);
    free(msg); free(esc_prof);

    if (handler) {
        handler->lpVtbl->AddRef(handler);
        handler->lpVtbl->Invoke(handler, S_OK, ctrl);
        handler->lpVtbl->Release(handler);
    }
    ctrl_release(ctrl);
    return S_OK;
}
static HRESULT STDMETHODCALLTYPE env_get_version(void *self, LPWSTR *out) {
    (void)self;
    if (!out) return E_POINTER;
    *out = utf8_to_cotask_wstr("131.0.2903.51");
    return S_OK;
}
static void *g_env_vtbl[] = {
    env_qi,                       /* 0  +0x00 */
    env_addref,                   /* 1  +0x08 */
    env_release,                  /* 2  +0x10 */
    env_create_ctrl,              /* 3  +0x18 CreateCoreWebView2Controller */
    stub_ok,                      /* 4  +0x20 CreateWebResourceResponse */
    env_get_version,              /* 5  +0x28 get_BrowserVersionString */
    stub_ok, stub_ok,             /* 6-7 NewBrowserVersionAvailable */
    stub_ok, stub_ok, stub_ok, stub_ok
};

/* ---------- Exported entry points ---------- */
HRESULT WINAPI CreateWebViewEnvironmentWithOptionsInternal(
    BOOL checkRunningInstance,
    int runtimeType,
    PCWSTR userDataFolder,
    IUnknown *environmentOptions,
    CompletedHandler *handler)
{
    (void)checkRunningInstance;
    (void)runtimeType;
    (void)environmentOptions;

    wlog("EmbeddedBrowserWebView.dll (Wayland Chromium bridge) active");
    char *prof = wstr_to_utf8(userDataFolder);
    wlog("CreateWebViewEnvironmentWithOptionsInternal(userDataFolder=%s, handler=%p)",
         prof ? prof : "(null)", (void *)handler);

    if (!ensure_host_connected()) {
        free(prof);
        if (handler) {
            handler->lpVtbl->AddRef(handler);
            handler->lpVtbl->Invoke(handler, E_FAIL, NULL);
            handler->lpVtbl->Release(handler);
        }
        return E_FAIL;
    }

    WV2Env *env = (WV2Env *)calloc(1, sizeof(WV2Env));
    env->lpVtbl = g_env_vtbl;
    env->ref = 1;
    snprintf(env->profile, sizeof(env->profile), "%s", prof ? prof : "default");
    free(prof);

    if (handler) {
        handler->lpVtbl->AddRef(handler);
        handler->lpVtbl->Invoke(handler, S_OK, env);
        handler->lpVtbl->Release(handler);
    }
    env_release(env);
    return S_OK;
}

HRESULT WINAPI DllCanUnloadNow(void) {
    return S_FALSE;
}

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved) {
    if (reason == DLL_PROCESS_ATTACH) {
        g_self_module = hinst;
        DisableThreadLibraryCalls(hinst);
        /* Pin ourselves in memory so WebView2Loader's FreeLibrary cannot unload active COM vtables */
        HMODULE pinned = NULL;
        GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_PIN | GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS,
                           (LPCWSTR)DllMain, &pinned);
        InitializeCriticalSection(&g_log_cs);
        InitializeCriticalSection(&g_net_cs);
        InitializeCriticalSection(&g_views_cs);
        /* No logging here: file I/O and filesystem scans under the loader
         * lock are unsafe. The log opens on the first wlog() outside
         * DllMain — the game calls CreateWebViewEnvironmentWithOptionsInternal
         * within milliseconds of loading us. */
    } else if (reason == DLL_PROCESS_DETACH) {
        /* This DLL is pinned in memory, so DETACH only runs at process
         * termination (reserved != NULL): the OS reclaims sockets and file
         * handles anyway, and doing I/O here under the loader lock is
         * unsafe. */
        if (reserved != NULL) return TRUE;
        if (g_sock != INVALID_SOCKET) {
            closesocket(g_sock);
            g_sock = INVALID_SOCKET;
        }
        if (g_log_fp) {
            fclose(g_log_fp);
            g_log_fp = NULL;
        }
    }
    return TRUE;
}
