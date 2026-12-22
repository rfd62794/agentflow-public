/* afshim - test-only Windows CLI shim.
 *
 * Why this exists: agentflow's headless.run launches the configured agent CLI
 * (claude/devin) via subprocess.run([cli, ...args]). On Windows the test
 * suite's fake CLIs used to be .cmd wrappers, but cmd.exe re-parses the
 * command line and mangles any argument containing quotes (the review
 * prompt always does), so the fake never ran and every e2e tick test failed
 * with 'X is not recognized as an internal or external command'.
 *
 * This launcher is a real PE executable, so the CRT hands it argv already
 * parsed under MSVCRT rules. It then re-quotes each argument under the same
 * rules and CreateProcessW's python.exe on <dir>\fake_<exestem>.py - a clean
 * round-trip that preserves quotes/newlines exactly.
 *
 * Build (gcc on this machine):
 *   gcc -O2 -o <name>.exe afshim.c
 * The exe name selects the script: claude.exe -> fake_claude.py beside it.
 */
#include <windows.h>
#include <stdio.h>
#include <wchar.h>
#include <stdlib.h>

static void append_arg(wchar_t *out, size_t *pos, size_t cap, const wchar_t *arg)
{
    /* MSVCRT CommandLineToArgvW quoting: wrap in '"', escape each '"' as '\"',
       and double every backslash that precedes a quote or sits at the end. */
    size_t i;
    int need = (arg[0] == L'\0');
    for (i = 0; arg[i]; i++)
        if (arg[i] == L' ' || arg[i] == L'\t' || arg[i] == L'"' || arg[i] == L'\n')
            need = 1;
    if (!need) {
        size_t l = wcslen(arg);
        if (*pos + l + 1 >= cap) l = cap - *pos - 1;
        wcsncpy_s(out + *pos, cap - *pos, arg, l);
        *pos += l;
        out[*pos] = L'\0';
        return;
    }
    if (*pos + 2 >= cap) return;
    out[(*pos)++] = L'"';
    for (i = 0; arg[i] && *pos + 4 < cap; i++) {
        if (arg[i] == L'\\') {
            size_t run = 0, k;
            while (arg[i] == L'\\' && *pos + 2 < cap) { run++; i++; }
            int dbl = (arg[i] == L'"' || arg[i] == L'\0');
            for (k = 0; k < run * (dbl ? 2 : 1) && *pos + 1 < cap; k++)
                out[(*pos)++] = L'\\';
            i--;
        } else if (arg[i] == L'"') {
            out[(*pos)++] = L'\\';
            out[(*pos)++] = L'"';
        } else {
            out[(*pos)++] = arg[i];
        }
    }
    if (*pos + 2 < cap) { out[(*pos)++] = L'"'; out[*pos] = L'\0'; }
}

static void append_sep(wchar_t *out, size_t *pos, size_t cap)
{
    if (*pos + 2 < cap) { out[(*pos)++] = L' '; out[*pos] = L'\0'; }
}

int wmain(int argc, wchar_t **argv)
{
    wchar_t self[MAX_PATH], dir[MAX_PATH], script[MAX_PATH * 2], stem[64];
    DWORD n = GetModuleFileNameW(NULL, self, MAX_PATH);
    if (!n) return 2;
    wchar_t *slash = wcsrchr(self, L'\\');
    if (!slash) return 2;
    *slash = L'\0';
    wcscpy_s(dir, MAX_PATH, self);

    /* exe stem -> fake_<stem>.py beside the exe */
    {
        wchar_t *name = slash + 1;
        wchar_t *dot = wcsrchr(name, L'.');
        size_t len = dot ? (size_t)(dot - name) : wcslen(name);
        if (len > 60) len = 60;
        wcsncpy_s(stem, 64, name, len);
        stem[len] = L'\0';
    }
    _snwprintf_s(script, MAX_PATH * 2, _TRUNCATE, L"%s\\fake_%s.py", dir, stem);

    wchar_t py[MAX_PATH];
    if (!SearchPathW(NULL, L"python.exe", NULL, MAX_PATH, py, NULL)) {
        fwprintf(stderr, L"afshim: python.exe not on PATH\n");
        return 2;
    }

    size_t cap = 8192 + (size_t)argc * 1024;
    wchar_t *cmd = (wchar_t *)malloc(cap * sizeof(wchar_t));
    if (!cmd) return 2;
    size_t pos = 0;
    cmd[0] = L'\0';
    append_arg(cmd, &pos, cap, py);
    append_sep(cmd, &pos, cap);
    append_arg(cmd, &pos, cap, script);
    for (int i = 1; i < argc; i++) {   /* argv[0] is this exe - never forward it */
        append_sep(cmd, &pos, cap);
        append_arg(cmd, &pos, cap, argv[i]);
    }

    STARTUPINFOW si;
    PROCESS_INFORMATION pi;
    ZeroMemory(&si, sizeof(si));
    si.cb = sizeof(si);
    ZeroMemory(&pi, sizeof(pi));
    BOOL ok = CreateProcessW(NULL, cmd, NULL, NULL, FALSE, 0, NULL, dir, &si, &pi);
    DWORD err = GetLastError();
    free(cmd);
    if (!ok) {
        fwprintf(stderr, L"afshim: CreateProcess failed %lu\n", err);
        return 2;
    }
    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 1;
    GetExitCodeProcess(pi.hProcess, &code);
    CloseHandle(pi.hProcess);
    CloseHandle(pi.hThread);
    return (int)code;
}
