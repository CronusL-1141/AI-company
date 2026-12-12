/* Build with MSVC from an x64 Developer PowerShell. The probe supplies all sidecars. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdio.h>
#include <stdlib.h>
#include <wchar.h>

static int fail(const wchar_t *step, DWORD error) {
    fwprintf(stderr, L"B0 %ls failed (%lu)\n", step, error);
    return 2;
}

static BOOL launch_id(const wchar_t *text) {
    return wcslen(text) == 36 && wcsspn(text, L"0123456789abcdef-") == 36;
}

static HANDLE new_job(void) {
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION info = {0};
    HANDLE job = CreateJobObjectW(NULL, NULL);
    if (job == NULL) {
        return NULL;
    }
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
    if (!SetInformationJobObject(job, JobObjectExtendedLimitInformation, &info, (DWORD)sizeof(info))) {
        DWORD error = GetLastError();
        CloseHandle(job);
        SetLastError(error);
        return NULL;
    }
    return job;
}

static DWORD run(const wchar_t *python, wchar_t *command, HANDLE job) {
    STARTUPINFOW startup = {0};
    PROCESS_INFORMATION process = {0};
    DWORD code = 2;
    startup.cb = (DWORD)sizeof(startup);
    startup.dwFlags = STARTF_USESTDHANDLES;
    startup.hStdInput = GetStdHandle(STD_INPUT_HANDLE);
    startup.hStdOutput = GetStdHandle(STD_OUTPUT_HANDLE);
    startup.hStdError = GetStdHandle(STD_ERROR_HANDLE);
    if (!CreateProcessW(python, command, NULL, NULL, TRUE, job ? CREATE_SUSPENDED : 0,
                        NULL, NULL, &startup, &process)) {
        return (DWORD)fail(L"CreateProcessW", GetLastError());
    }
    if (job && (!AssignProcessToJobObject(job, process.hProcess) || ResumeThread(process.hThread) == (DWORD)-1)) {
        code = (DWORD)fail(L"start job fixture", GetLastError());
        TerminateProcess(process.hProcess, code);
    }
    if (WaitForSingleObject(process.hProcess, INFINITE) == WAIT_OBJECT_0) {
        GetExitCodeProcess(process.hProcess, &code);
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return code;
}

int wmain(int argc, wchar_t **argv) {
    wchar_t module[MAX_PATH];
    wchar_t sidecar[MAX_PATH];
    wchar_t python[MAX_PATH] = {0};
    wchar_t command[2 * MAX_PATH + 100];
    const wchar_t *role = NULL;
    const wchar_t *id = L"";
    DWORD size = GetModuleFileNameW(NULL, module, (DWORD)_countof(module));
    if (size == 0 || size == _countof(module)) {
        return fail(L"locate entry fixture", GetLastError());
    }
    wchar_t *separator = wcsrchr(module, L'\\');
    if (separator == NULL) {
        return fail(L"locate executable directory", ERROR_INVALID_NAME);
    }
    wchar_t *name = separator + 1;
    if (!wcscmp(name, L"b0-headers.exe") && argc == 1) {
        role = L"headers";
    } else if (!wcscmp(name, L"b0-host.exe") && argc == 3 && !wcscmp(argv[1], L"open-session")) {
        role = L"open-session";
        id = argv[2];
    } else if (!wcscmp(name, L"b0-cli.exe") && argc == 4 && !wcscmp(argv[1], L"launch") &&
               !wcscmp(argv[2], L"--manual")) {
        role = L"manual-session";
        id = argv[3];
    } else if (!wcscmp(name, L"b0-job.exe") && argc == 1) {
        role = L"api";
    }
    if (!role || (*id && !launch_id(id))) {
        return fail(L"validate fixture arguments", ERROR_INVALID_PARAMETER);
    }
    *name = L'\0';
    if (swprintf_s(sidecar, _countof(sidecar), L"%lspython-path.txt", module) < 0) {
        return fail(L"locate temporary interpreter path", ERROR_BUFFER_OVERFLOW);
    }
    FILE *file = NULL;
    if (_wfopen_s(&file, sidecar, L"rb") != 0) {
        return fail(L"read temporary interpreter path", ERROR_FILE_NOT_FOUND);
    }
    size_t length = fread(python, sizeof(*python), _countof(python) - 1, file);
    BOOL complete = !ferror(file) && feof(file);
    fclose(file);
    if (!complete || !length || wcschr(python, L'"')) {
        return fail(L"parse temporary interpreter path", ERROR_INVALID_DATA);
    }
    if (swprintf_s(command, _countof(command), L"\"%ls\" -I -S \"%lsfixture.py\" %ls %ls",
                   python, module, role, id) < 0) {
        return fail(L"format fixture command", ERROR_BUFFER_OVERFLOW);
    }
    HANDLE job = NULL;
    if (!wcscmp(role, L"api")) {
        job = new_job();
        if (job == NULL) {
            return fail(L"create probe job", GetLastError());
        }
    }
    DWORD code = run(python, command, job);
    if (job != NULL) {
        CloseHandle(job);
    }
    return (int)code;
}
