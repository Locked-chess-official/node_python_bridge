// nodebridge python shim (Windows): runs the interpreter whose path is stored (UTF-8) in
// "<shim dir>\nodebridge-python.txt", forwarding all arguments, std handles and the exit code.
// Built with -DNB_PY_LAUNCHER (installed as py.exe) it also understands the py launcher's
// leading switches: -V:<x>, -<n>[.<m>][-32|-64|-arm64], -2, -3 are dropped (the shim always runs
// the recorded interpreter); -0 / -0p / --list / --list-paths print it.
// No C runtime: links against kernel32 only.
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#define NB_PATH_CAP 32768

static void* xalloc(SIZE_T n) { return HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, n); }

static DWORD wlen(const wchar_t* s) { DWORD n = 0; while (s[n]) n++; return n; }

static int ieq(const wchar_t* a, const wchar_t* b) {
  for (;; a++, b++) {
    wchar_t x = *a, y = *b;
    if (x >= L'A' && x <= L'Z') x = (wchar_t)(x + 32);
    if (y >= L'A' && y <= L'Z') y = (wchar_t)(y + 32);
    if (x != y) return 0;
    if (!x) return 1;
  }
}

static void write_console(DWORD std, const wchar_t* s) {
  HANDLE h = GetStdHandle(std);
  DWORD mode, n;
  if (!h || h == INVALID_HANDLE_VALUE) return;
  if (GetConsoleMode(h, &mode)) {
    WriteConsoleW(h, s, wlen(s), &n, NULL);
  } else {
    char* buf = (char*)xalloc(NB_PATH_CAP * 3);
    int len = WideCharToMultiByte(CP_UTF8, 0, s, -1, buf, NB_PATH_CAP * 3, NULL, NULL);
    if (len > 1) WriteFile(h, buf, (DWORD)(len - 1), &n, NULL);
    HeapFree(GetProcessHeap(), 0, buf);
  }
}

static wchar_t* g_target;
static char* g_raw;

static int read_target(void) {
  g_target = (wchar_t*)xalloc(NB_PATH_CAP * sizeof(wchar_t));
  g_raw = (char*)xalloc(NB_PATH_CAP * 3);
  wchar_t* path = (wchar_t*)xalloc(NB_PATH_CAP * sizeof(wchar_t));
  DWORD n = GetModuleFileNameW(NULL, path, NB_PATH_CAP);
  if (!n || n >= NB_PATH_CAP) return 0;
  DWORD i = n;
  while (i && path[i - 1] != L'\\') i--;
  const wchar_t* name = L"nodebridge-python.txt";
  DWORD k = 0;
  while (name[k] && i + k + 1 < NB_PATH_CAP) { path[i + k] = name[k]; k++; }
  path[i + k] = 0;
  HANDLE h = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                         NULL, OPEN_EXISTING, 0, NULL);
  if (h == INVALID_HANDLE_VALUE) return 0;
  DWORD got = 0;
  BOOL ok = ReadFile(h, g_raw, NB_PATH_CAP * 3 - 1, &got, NULL);
  CloseHandle(h);
  if (!ok) return 0;
  g_raw[got] = 0;
  char* s = g_raw;
  if (got >= 3 && (unsigned char)s[0] == 0xEF && (unsigned char)s[1] == 0xBB && (unsigned char)s[2] == 0xBF) s += 3;
  DWORD len = 0;
  while (s[len]) len++;
  while (len && (s[len - 1] == '\n' || s[len - 1] == '\r' || s[len - 1] == ' ')) s[--len] = 0;
  if (!len) return 0;
  return MultiByteToWideChar(CP_UTF8, 0, s, -1, g_target, NB_PATH_CAP) > 0;
}

static const wchar_t* skip_ws(const wchar_t* p) {
  while (*p == L' ' || *p == L'\t') p++;
  return p;
}

// end of the argument starting at p (p not whitespace), CommandLineToArgvW quoting rules
static const wchar_t* arg_end(const wchar_t* p) {
  int inq = 0;
  while (*p) {
    if (*p == L'"') inq = !inq;
    else if (!inq && (*p == L' ' || *p == L'\t')) break;
    p++;
  }
  return p;
}

static const wchar_t* skip_argv0(const wchar_t* cl) {
  const wchar_t* p = skip_ws(cl);
  if (*p == L'"') { p++; while (*p && *p != L'"') p++; if (*p) p++; }
  else p = arg_end(p);
  return skip_ws(p);
}

#ifdef NB_PY_LAUNCHER
static void arg_text(const wchar_t* p, const wchar_t* e, wchar_t* out, DWORD cap) {
  DWORD n = 0;
  for (; p < e && n + 1 < cap; p++) if (*p != L'"') out[n++] = *p;
  out[n] = 0;
}

static int is_version_switch(const wchar_t* a) {
  if (a[0] != L'-' && a[0] != L'/') return 0;
  const wchar_t* p = a + 1;
  if ((p[0] == L'V' || p[0] == L'v') && p[1] == L':') return 1;
  if (*p < L'0' || *p > L'9') return 0;
  while (*p >= L'0' && *p <= L'9') p++;
  if (*p == L'.') { p++; while (*p >= L'0' && *p <= L'9') p++; }
  if (*p == L'-') return 1;           // -3-64, -3.12-arm64
  return *p == 0;                     // -3, -3.12
}

static int is_list_switch(const wchar_t* a) {
  return ieq(a, L"-0") || ieq(a, L"-0p") || ieq(a, L"--list") || ieq(a, L"--list-paths");
}
#endif

static wchar_t* g_cmd;

void __stdcall nb_shim_entry(void) {
  DWORD code = 106;
  if (!read_target()) {
    write_console(STD_ERROR_HANDLE, L"nodebridge python shim: cannot read nodebridge-python.txt\n");
    ExitProcess(code);
  }
  g_cmd = (wchar_t*)xalloc(NB_PATH_CAP * 2 * sizeof(wchar_t));
  const wchar_t* rest = skip_argv0(GetCommandLineW());
#ifdef NB_PY_LAUNCHER
  for (;;) {
    const wchar_t* e = arg_end(rest);
    if (e == rest) break;
    wchar_t a[128];
    arg_text(rest, e, a, 128);
    if (is_list_switch(a)) {
      write_console(STD_OUTPUT_HANDLE, L" -V:nodebridge * ");
      write_console(STD_OUTPUT_HANDLE, g_target);
      write_console(STD_OUTPUT_HANDLE, L"\n");
      ExitProcess(0);
    }
    if (!is_version_switch(a)) break;
    rest = skip_ws(e);
  }
#endif
  DWORD n = 0;
  g_cmd[n++] = L'"';
  for (const wchar_t* p = g_target; *p && n < NB_PATH_CAP; p++) g_cmd[n++] = *p;
  g_cmd[n++] = L'"';
  if (*rest) {
    g_cmd[n++] = L' ';
    for (const wchar_t* p = rest; *p && n + 1 < NB_PATH_CAP * 2; p++) g_cmd[n++] = *p;
  }
  g_cmd[n] = 0;
  STARTUPINFOW si;
  PROCESS_INFORMATION pi;

  for (DWORD i = 0; i < sizeof si; i++) ((volatile char*)&si)[i] = 0;
  for (DWORD i = 0; i < sizeof pi; i++) ((volatile char*)&pi)[i] = 0;
  si.cb = sizeof si;

  if (!CreateProcessW(g_target, g_cmd, NULL, NULL, TRUE, 0, NULL, NULL, &si, &pi)) {
    write_console(STD_ERROR_HANDLE, L"nodebridge python shim: cannot start ");
    write_console(STD_ERROR_HANDLE, g_target);
    write_console(STD_ERROR_HANDLE, L"\n");
    ExitProcess(106);
  }
  CloseHandle(pi.hThread);
  WaitForSingleObject(pi.hProcess, INFINITE);   // callers see the interpreter's exit code
  if (!GetExitCodeProcess(pi.hProcess, &code)) code = 1;
  CloseHandle(pi.hProcess);
  ExitProcess(code);
}




