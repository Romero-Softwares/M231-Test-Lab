#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#pragma warning(disable: 4152)
#endif

typedef DWORD FT_STATUS;
typedef void *FT_HANDLE;

static HMODULE real_dll = NULL;
static INIT_ONCE init_once = INIT_ONCE_STATIC_INIT;
static CRITICAL_SECTION log_lock;
static INIT_ONCE log_lock_once = INIT_ONCE_STATIC_INIT;

static BOOL CALLBACK init_log_lock(PINIT_ONCE once, PVOID parameter, PVOID *context) {
    (void)once; (void)parameter; (void)context;
    InitializeCriticalSection(&log_lock);
    return TRUE;
}

static void ensure_log_lock(void) {
    InitOnceExecuteOnce(&log_lock_once, init_log_lock, NULL, NULL);
}

static void module_directory(wchar_t *buffer, DWORD size) {
    HMODULE self = NULL;
    DWORD length;
    GetModuleHandleExW(
        GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
        (LPCWSTR)(const void *)&module_directory, &self);
    length = GetModuleFileNameW(self, buffer, size);
    while (length > 0 && buffer[length - 1] != L'\\' && buffer[length - 1] != L'/') length--;
    buffer[length] = L'\0';
}

static BOOL CALLBACK load_real_dll(PINIT_ONCE once, PVOID parameter, PVOID *context) {
    wchar_t path[MAX_PATH * 4];
    (void)once; (void)parameter; (void)context;
    module_directory(path, (DWORD)(sizeof(path) / sizeof(path[0])));
    wcscat_s(path, sizeof(path) / sizeof(path[0]), L"FTD2XX_real.dll");
    real_dll = LoadLibraryW(path);
    return real_dll != NULL;
}

static BOOL ensure_real(void) {
    return InitOnceExecuteOnce(&init_once, load_real_dll, NULL, NULL) && real_dll != NULL;
}

static FARPROC real_proc(const char *name) {
    if (!ensure_real()) return NULL;
    return GetProcAddress(real_dll, name);
}

static void utf8_path(char *output, DWORD output_size) {
    wchar_t wide[MAX_PATH * 4];
    DWORD length = GetEnvironmentVariableW(L"ANYTEST_CAPTURE_LOG", wide, (DWORD)(sizeof(wide) / sizeof(wide[0])));
    if (length == 0 || length >= sizeof(wide) / sizeof(wide[0])) {
        strcpy_s(output, output_size, "anytest-capture.jsonl");
        return;
    }
    WideCharToMultiByte(CP_UTF8, 0, wide, -1, output, (int)output_size, NULL, NULL);
}

static void write_event(const char *api, FT_STATUS status, DWORD requested, DWORD actual,
                        const void *data, DWORD data_length) {
    char path[MAX_PATH * 4];
    char *line;
    size_t total = 512 + ((size_t)data_length * 2) + 64;
    SYSTEMTIME now;
    HANDLE file;
    DWORD written;
    size_t position;
    DWORD index;
    utf8_path(path, (DWORD)sizeof(path));
    line = (char *)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, total);
    if (!line) return;
    GetLocalTime(&now);
    position = (size_t)_snprintf_s(
        line, total, _TRUNCATE,
        "{\"ts\":\"%04u-%02u-%02uT%02u:%02u:%02u.%03u\",\"pid\":%lu,\"tid\":%lu,\"api\":\"%s\",\"status\":%lu,\"requested\":%lu,\"actual\":%lu,\"data_hex\":\"",
        now.wYear, now.wMonth, now.wDay, now.wHour, now.wMinute, now.wSecond, now.wMilliseconds,
        (unsigned long)GetCurrentProcessId(), (unsigned long)GetCurrentThreadId(), api,
        (unsigned long)status, (unsigned long)requested, (unsigned long)actual);
    for (index = 0; index < data_length && position + 3 < total; index++) {
        position += (size_t)_snprintf_s(
            line + position, total - position, _TRUNCATE, "%02X", ((const BYTE *)data)[index]);
    }
    position += (size_t)_snprintf_s(line + position, total - position, _TRUNCATE, "\"}\r\n");
    ensure_log_lock();
    EnterCriticalSection(&log_lock);
    file = CreateFileA(
        path, FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        NULL, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (file != INVALID_HANDLE_VALUE) {
        WriteFile(file, line, (DWORD)position, &written, NULL);
        CloseHandle(file);
    }
    LeaveCriticalSection(&log_lock);
    HeapFree(GetProcessHeap(), 0, line);
}

typedef FT_STATUS (WINAPI *ft_create_list_fn)(DWORD *);
typedef FT_STATUS (WINAPI *ft_get_detail_fn)(DWORD, DWORD *, DWORD *, DWORD *, DWORD *, char *, char *, FT_HANDLE *);
typedef FT_STATUS (WINAPI *ft_open_fn)(int, FT_HANDLE *);
typedef FT_STATUS (WINAPI *ft_open_ex_fn)(void *, DWORD, FT_HANDLE *);
typedef FT_STATUS (WINAPI *ft_close_fn)(FT_HANDLE);
typedef FT_STATUS (WINAPI *ft_read_fn)(FT_HANDLE, void *, DWORD, DWORD *);
typedef FT_STATUS (WINAPI *ft_write_fn)(FT_HANDLE, const void *, DWORD, DWORD *);
typedef FT_STATUS (WINAPI *ft_queue_fn)(FT_HANDLE, DWORD *);
typedef FT_STATUS (WINAPI *ft_purge_fn)(FT_HANDLE, DWORD);
typedef FT_STATUS (WINAPI *ft_baud_fn)(FT_HANDLE, DWORD);
typedef FT_STATUS (WINAPI *ft_data_fn)(FT_HANDLE, BYTE, BYTE, BYTE);
typedef FT_STATUS (WINAPI *ft_flow_fn)(FT_HANDLE, USHORT, BYTE, BYTE);
typedef FT_STATUS (WINAPI *ft_timeouts_fn)(FT_HANDLE, DWORD, DWORD);
typedef FT_STATUS (WINAPI *ft_latency_fn)(FT_HANDLE, BYTE);
typedef FT_STATUS (WINAPI *ft_usb_fn)(FT_HANDLE, DWORD, DWORD);
typedef FT_STATUS (WINAPI *ft_deadman_fn)(FT_HANDLE, DWORD);
typedef FT_STATUS (WINAPI *ft_reset_fn)(FT_HANDLE);

static ft_create_list_fn p_FT_CreateDeviceInfoList;
static ft_get_detail_fn p_FT_GetDeviceInfoDetail;
static ft_open_fn p_FT_Open;
static ft_open_ex_fn p_FT_OpenEx;
static ft_close_fn p_FT_Close;
static ft_read_fn p_FT_Read;
static ft_write_fn p_FT_Write;
static ft_queue_fn p_FT_GetQueueStatus;
static ft_purge_fn p_FT_Purge;
static ft_baud_fn p_FT_SetBaudRate;
static ft_data_fn p_FT_SetDataCharacteristics;
static ft_flow_fn p_FT_SetFlowControl;
static ft_timeouts_fn p_FT_SetTimeouts;
static ft_latency_fn p_FT_SetLatencyTimer;
static ft_usb_fn p_FT_SetUSBParameters;
static ft_deadman_fn p_FT_SetDeadmanTimeout;
static ft_reset_fn p_FT_ResetDevice;

#define LOAD(name) do { if (!p_##name) p_##name = (void *)real_proc(#name); } while (0)

__declspec(dllexport) FT_STATUS WINAPI FT_CreateDeviceInfoList(DWORD *count) {
    FT_STATUS status; LOAD(FT_CreateDeviceInfoList); if (!p_FT_CreateDeviceInfoList) return 3;
    status = p_FT_CreateDeviceInfoList(count);
    write_event("FT_CreateDeviceInfoList", status, 0, count ? *count : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetDeviceInfoDetail(DWORD index, DWORD *flags, DWORD *type, DWORD *id, DWORD *location, char *serial, char *description, FT_HANDLE *handle) {
    FT_STATUS status; LOAD(FT_GetDeviceInfoDetail); if (!p_FT_GetDeviceInfoDetail) return 3;
    status = p_FT_GetDeviceInfoDetail(index, flags, type, id, location, serial, description, handle);
    write_event("FT_GetDeviceInfoDetail", status, index, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Open(int index, FT_HANDLE *handle) {
    FT_STATUS status; LOAD(FT_Open); if (!p_FT_Open) return 3; status = p_FT_Open(index, handle);
    write_event("FT_Open", status, index, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_OpenEx(void *argument, DWORD flags, FT_HANDLE *handle) {
    FT_STATUS status; LOAD(FT_OpenEx); if (!p_FT_OpenEx) return 3; status = p_FT_OpenEx(argument, flags, handle);
    write_event("FT_OpenEx", status, flags, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Close(FT_HANDLE handle) {
    FT_STATUS status; LOAD(FT_Close); if (!p_FT_Close) return 3; status = p_FT_Close(handle);
    write_event("FT_Close", status, 0, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Read(FT_HANDLE handle, void *buffer, DWORD requested, DWORD *actual) {
    FT_STATUS status; LOAD(FT_Read); if (!p_FT_Read) return 3; status = p_FT_Read(handle, buffer, requested, actual);
    write_event("FT_Read", status, requested, actual ? *actual : 0, buffer, actual ? *actual : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Write(FT_HANDLE handle, const void *buffer, DWORD requested, DWORD *actual) {
    FT_STATUS status; LOAD(FT_Write); if (!p_FT_Write) return 3; status = p_FT_Write(handle, buffer, requested, actual);
    write_event("FT_Write", status, requested, actual ? *actual : 0, buffer, actual ? *actual : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetQueueStatus(FT_HANDLE handle, DWORD *count) {
    FT_STATUS status; LOAD(FT_GetQueueStatus); if (!p_FT_GetQueueStatus) return 3; status = p_FT_GetQueueStatus(handle, count);
    write_event("FT_GetQueueStatus", status, 0, count ? *count : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Purge(FT_HANDLE handle, DWORD mask) {
    FT_STATUS status; LOAD(FT_Purge); if (!p_FT_Purge) return 3; status = p_FT_Purge(handle, mask);
    write_event("FT_Purge", status, mask, 0, NULL, 0); return status;
}

#define WRAP_ONE(name, type, label) \
__declspec(dllexport) FT_STATUS WINAPI name(FT_HANDLE handle, type value) { \
    FT_STATUS status; LOAD(name); if (!p_##name) return 3; status = p_##name(handle, value); \
    write_event(label, status, value, 0, NULL, 0); return status; }
WRAP_ONE(FT_SetBaudRate, DWORD, "FT_SetBaudRate")
WRAP_ONE(FT_SetLatencyTimer, BYTE, "FT_SetLatencyTimer")
WRAP_ONE(FT_SetDeadmanTimeout, DWORD, "FT_SetDeadmanTimeout")

__declspec(dllexport) FT_STATUS WINAPI FT_ResetDevice(FT_HANDLE handle) {
    FT_STATUS status; LOAD(FT_ResetDevice); if (!p_FT_ResetDevice) return 3; status = p_FT_ResetDevice(handle);
    write_event("FT_ResetDevice", status, 0, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetDataCharacteristics(FT_HANDLE h, BYTE w, BYTE s, BYTE p) {
    FT_STATUS status; LOAD(FT_SetDataCharacteristics); if (!p_FT_SetDataCharacteristics) return 3;
    status = p_FT_SetDataCharacteristics(h, w, s, p); write_event("FT_SetDataCharacteristics", status, w, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetFlowControl(FT_HANDLE h, USHORT f, BYTE xon, BYTE xoff) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, USHORT, BYTE, BYTE); fn_type fn = (fn_type)real_proc("FT_SetFlowControl");
    FT_STATUS status = fn ? fn(h, f, xon, xoff) : 3; write_event("FT_SetFlowControl", status, f, ((DWORD)xon << 8) | xoff, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetTimeouts(FT_HANDLE h, DWORD r, DWORD w) {
    FT_STATUS status; LOAD(FT_SetTimeouts); if (!p_FT_SetTimeouts) return 3;
    status = p_FT_SetTimeouts(h, r, w); write_event("FT_SetTimeouts", status, r, w, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetUSBParameters(FT_HANDLE h, DWORD in, DWORD out) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD, DWORD); fn_type fn = (fn_type)real_proc("FT_SetUSBParameters");
    FT_STATUS status = fn ? fn(h, in, out) : 3; write_event("FT_SetUSBParameters", status, in, out, NULL, 0); return status;
}

#define WRAP_HANDLE(name) \
__declspec(dllexport) FT_STATUS WINAPI name(FT_HANDLE handle) { \
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE); fn_type fn = (fn_type)real_proc(#name); \
    FT_STATUS status = fn ? fn(handle) : 3; write_event(#name, status, 0, 0, NULL, 0); return status; }

WRAP_HANDLE(FT_SetBreakOn)
WRAP_HANDLE(FT_SetBreakOff)
WRAP_HANDLE(FT_SetDtr)
WRAP_HANDLE(FT_ClrDtr)
WRAP_HANDLE(FT_SetRts)
WRAP_HANDLE(FT_ClrRts)
WRAP_HANDLE(FT_CyclePort)
WRAP_HANDLE(FT_Rescan)
WRAP_HANDLE(FT_ResetPort)

__declspec(dllexport) FT_STATUS WINAPI FT_ListDevices(void *arg1, void *arg2, DWORD flags) {
    typedef FT_STATUS (WINAPI *fn_type)(void *, void *, DWORD); fn_type fn = (fn_type)real_proc("FT_ListDevices");
    FT_STATUS status = fn ? fn(arg1, arg2, flags) : 3; write_event("FT_ListDevices", status, flags, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetDeviceInfo(FT_HANDLE handle, DWORD *type, DWORD *id, char *serial, char *description, void *dummy) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD *, DWORD *, char *, char *, void *); fn_type fn = (fn_type)real_proc("FT_GetDeviceInfo");
    FT_STATUS status = fn ? fn(handle, type, id, serial, description, dummy) : 3; write_event("FT_GetDeviceInfo", status, 0, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetStatus(FT_HANDLE handle, DWORD *rx, DWORD *tx, DWORD *events) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD *, DWORD *, DWORD *); fn_type fn = (fn_type)real_proc("FT_GetStatus");
    FT_STATUS status = fn ? fn(handle, rx, tx, events) : 3; write_event("FT_GetStatus", status, 0, rx ? *rx : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetChars(FT_HANDLE handle, BYTE event_char, BYTE event_enabled, BYTE error_char) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, BYTE, BYTE, BYTE); fn_type fn = (fn_type)real_proc("FT_SetChars");
    FT_STATUS status = fn ? fn(handle, event_char, event_enabled, error_char) : 3; write_event("FT_SetChars", status, event_char, error_char, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetEventNotification(FT_HANDLE handle, DWORD mask, void *param) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD, void *); fn_type fn = (fn_type)real_proc("FT_SetEventNotification");
    FT_STATUS status = fn ? fn(handle, mask, param) : 3; write_event("FT_SetEventNotification", status, mask, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetBitMode(FT_HANDLE handle, BYTE mask, BYTE mode) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, BYTE, BYTE); fn_type fn = (fn_type)real_proc("FT_SetBitMode");
    FT_STATUS status = fn ? fn(handle, mask, mode) : 3; write_event("FT_SetBitMode", status, mask, mode, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetBitMode(FT_HANDLE handle, BYTE *mode) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, BYTE *); fn_type fn = (fn_type)real_proc("FT_GetBitMode");
    FT_STATUS status = fn ? fn(handle, mode) : 3; write_event("FT_GetBitMode", status, 0, mode ? *mode : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetModemStatus(FT_HANDLE handle, DWORD *value) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD *); fn_type fn = (fn_type)real_proc("FT_GetModemStatus");
    FT_STATUS status = fn ? fn(handle, value) : 3; write_event("FT_GetModemStatus", status, 0, value ? *value : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetVIDPID(DWORD vid, DWORD pid) {
    typedef FT_STATUS (WINAPI *fn_type)(DWORD, DWORD); fn_type fn = (fn_type)real_proc("FT_SetVIDPID");
    FT_STATUS status = fn ? fn(vid, pid) : 3; write_event("FT_SetVIDPID", status, vid, pid, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetVIDPID(DWORD *vid, DWORD *pid) {
    typedef FT_STATUS (WINAPI *fn_type)(DWORD *, DWORD *); fn_type fn = (fn_type)real_proc("FT_GetVIDPID");
    FT_STATUS status = fn ? fn(vid, pid) : 3; write_event("FT_GetVIDPID", status, vid ? *vid : 0, pid ? *pid : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetComPortNumber(FT_HANDLE handle, LONG *number) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, LONG *); fn_type fn = (fn_type)real_proc("FT_GetComPortNumber");
    FT_STATUS status = fn ? fn(handle, number) : 3; write_event("FT_GetComPortNumber", status, 0, number ? (DWORD)*number : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetDeviceLocId(FT_HANDLE handle, DWORD *location) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD *); fn_type fn = (fn_type)real_proc("FT_GetDeviceLocId");
    FT_STATUS status = fn ? fn(handle, location) : 3; write_event("FT_GetDeviceLocId", status, 0, location ? *location : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetResetPipeRetryCount(FT_HANDLE handle, DWORD count) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD); fn_type fn = (fn_type)real_proc("FT_SetResetPipeRetryCount");
    FT_STATUS status = fn ? fn(handle, count) : 3; write_event("FT_SetResetPipeRetryCount", status, count, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetLibraryVersion(DWORD *version) {
    typedef FT_STATUS (WINAPI *fn_type)(DWORD *); fn_type fn = (fn_type)real_proc("FT_GetLibraryVersion");
    FT_STATUS status = fn ? fn(version) : 3; write_event("FT_GetLibraryVersion", status, 0, version ? *version : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetDriverVersion(FT_HANDLE handle, DWORD *version) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD *); fn_type fn = (fn_type)real_proc("FT_GetDriverVersion");
    FT_STATUS status = fn ? fn(handle, version) : 3; write_event("FT_GetDriverVersion", status, 0, version ? *version : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_Read(FT_HANDLE handle, void *data) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, void *); fn_type fn = (fn_type)real_proc("FT_EE_Read");
    FT_STATUS status = fn ? fn(handle, data) : 3; write_event("FT_EE_Read", status, 0, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_Program(FT_HANDLE handle, void *data) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, void *); fn_type fn = (fn_type)real_proc("FT_EE_Program");
    FT_STATUS status = fn ? fn(handle, data) : 3; write_event("FT_EE_Program", status, 0, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_UASize(FT_HANDLE handle, DWORD *size) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD *); fn_type fn = (fn_type)real_proc("FT_EE_UASize");
    FT_STATUS status = fn ? fn(handle, size) : 3; write_event("FT_EE_UASize", status, 0, size ? *size : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_UARead(FT_HANDLE handle, BYTE *data, DWORD size, DWORD *read_count) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, BYTE *, DWORD, DWORD *); fn_type fn = (fn_type)real_proc("FT_EE_UARead");
    FT_STATUS status = fn ? fn(handle, data, size, read_count) : 3; write_event("FT_EE_UARead", status, size, read_count ? *read_count : 0, data, read_count ? *read_count : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_UAWrite(FT_HANDLE handle, BYTE *data, DWORD size) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, BYTE *, DWORD); fn_type fn = (fn_type)real_proc("FT_EE_UAWrite");
    FT_STATUS status = fn ? fn(handle, data, size) : 3; write_event("FT_EE_UAWrite", status, size, size, data, size); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EraseEE(FT_HANDLE handle) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE); fn_type fn = (fn_type)real_proc("FT_EraseEE");
    return fn ? fn(handle) : 3;
}

__declspec(dllexport) FT_STATUS WINAPI FT_SetDivisor(FT_HANDLE handle, DWORD divisor) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, DWORD); fn_type fn = (fn_type)real_proc("FT_SetDivisor");
    FT_STATUS status = fn ? fn(handle, divisor) : 3; write_event("FT_SetDivisor", status, divisor, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetLatencyTimer(FT_HANDLE handle, BYTE *value) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, BYTE *); fn_type fn = (fn_type)real_proc("FT_GetLatencyTimer");
    FT_STATUS status = fn ? fn(handle, value) : 3; write_event("FT_GetLatencyTimer", status, 0, value ? *value : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetNumberOfDevices(int *count, char **names, int flags) {
    typedef FT_STATUS (WINAPI *fn_type)(int *, char **, int); fn_type fn = (fn_type)real_proc("FT_GetNumberOfDevices");
    FT_STATUS status = fn ? fn(count, names, flags) : 3; write_event("FT_GetNumberOfDevices", status, flags, count ? (DWORD)*count : 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_GetDeviceString(int index, char **value, int flags) {
    typedef FT_STATUS (WINAPI *fn_type)(int, char **, int); fn_type fn = (fn_type)real_proc("FT_GetDeviceString");
    FT_STATUS status = fn ? fn(index, value, flags) : 3; write_event("FT_GetDeviceString", status, index, flags, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_OpenByIndex(int index, int *output) {
    typedef FT_STATUS (WINAPI *fn_type)(int, int *); fn_type fn = (fn_type)real_proc("FT_OpenByIndex");
    FT_STATUS status = fn ? fn(index, output) : 3; write_event("FT_OpenByIndex", status, index, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_OpenBySerialNumber(char **serial, int flags, int *output) {
    typedef FT_STATUS (WINAPI *fn_type)(char **, int, int *); fn_type fn = (fn_type)real_proc("FT_OpenBySerialNumber");
    FT_STATUS status = fn ? fn(serial, flags, output) : 3; write_event("FT_OpenBySerialNumber", status, flags, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_OpenByDescription(char **description, int flags, int *output) {
    typedef FT_STATUS (WINAPI *fn_type)(char **, int, int *); fn_type fn = (fn_type)real_proc("FT_OpenByDescription");
    FT_STATUS status = fn ? fn(description, flags, output) : 3; write_event("FT_OpenByDescription", status, flags, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Read_Bytes(int raw, BYTE *buffer, int requested, int *read_count) {
    typedef FT_STATUS (WINAPI *fn_type)(int, BYTE *, int, int *); fn_type fn = (fn_type)real_proc("FT_Read_Bytes");
    FT_STATUS status = fn ? fn(raw, buffer, requested, read_count) : 3; write_event("FT_Read_Bytes", status, (DWORD)requested, read_count ? (DWORD)*read_count : 0, buffer, read_count ? (DWORD)*read_count : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Write_Bytes(int raw, BYTE *buffer, int requested, int *written) {
    typedef FT_STATUS (WINAPI *fn_type)(int, BYTE *, int, int *); fn_type fn = (fn_type)real_proc("FT_Write_Bytes");
    FT_STATUS status = fn ? fn(raw, buffer, requested, written) : 3; write_event("FT_Write_Bytes", status, (DWORD)requested, written ? (DWORD)*written : 0, buffer, written ? (DWORD)*written : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Read_String(int raw, char *buffer, int requested, int *read_count) {
    typedef FT_STATUS (WINAPI *fn_type)(int, char *, int, int *); fn_type fn = (fn_type)real_proc("FT_Read_String");
    FT_STATUS status = fn ? fn(raw, buffer, requested, read_count) : 3; write_event("FT_Read_String", status, (DWORD)requested, read_count ? (DWORD)*read_count : 0, buffer, read_count ? (DWORD)*read_count : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_Write_String(int raw, char *buffer, int requested, int *written) {
    typedef FT_STATUS (WINAPI *fn_type)(int, char *, int, int *); fn_type fn = (fn_type)real_proc("FT_Write_String");
    FT_STATUS status = fn ? fn(raw, buffer, requested, written) : 3; write_event("FT_Write_String", status, (DWORD)requested, written ? (DWORD)*written : 0, buffer, written ? (DWORD)*written : 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_ReadEx(FT_HANDLE handle, void *data, char *manufacturer, char *manufacturer_id, char *description, char *serial) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, void *, char *, char *, char *, char *); fn_type fn = (fn_type)real_proc("FT_EE_ReadEx");
    FT_STATUS status = fn ? fn(handle, data, manufacturer, manufacturer_id, description, serial) : 3; write_event("FT_EE_ReadEx", status, 0, 0, NULL, 0); return status;
}

__declspec(dllexport) FT_STATUS WINAPI FT_EE_ProgramEx(FT_HANDLE handle, void *data, char *manufacturer, char *manufacturer_id, char *description, char *serial) {
    typedef FT_STATUS (WINAPI *fn_type)(FT_HANDLE, void *, char *, char *, char *, char *); fn_type fn = (fn_type)real_proc("FT_EE_ProgramEx");
    FT_STATUS status = fn ? fn(handle, data, manufacturer, manufacturer_id, description, serial) : 3; write_event("FT_EE_ProgramEx", status, 0, 0, NULL, 0); return status;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID reserved) {
    (void)instance; (void)reason; (void)reserved; return TRUE;
}
