#include "vendor/wcap/wcap.h"
#include <shellapi.h>
#include <mmsystem.h>
#include <wtsapi32.h>

static void FatalHR(HRESULT hr) {
    printf("{\"event\":\"error\",\"code\":\"hresult\",\"hresult\":\"0x%08lx\"}\n", (unsigned long)hr);
    fflush(stdout);
    ExitProcess(3);
}
#undef HR
#define HR(call) do { HRESULT result_ = (call); if (FAILED(result_)) FatalHR(result_); } while (0)

static int EncoderMessage(HWND window, LPCWSTR text, LPCWSTR title, UINT flags) {
    (void)window; (void)text; (void)title; (void)flags;
    puts("{\"event\":\"warning\",\"code\":\"encoder-attempt-failed\"}");
    fflush(stdout);
    return IDOK;
}
#define MessageBoxW EncoderMessage
#include "vendor/wcap/wcap_encoder.h"
#undef MessageBoxW

#pragma comment(lib, "d3d11")
#pragma comment(lib, "dxgi")
#pragma comment(lib, "d3dcompiler")
#pragma comment(lib, "dwmapi")
#pragma comment(lib, "runtimeobject")
#pragma comment(lib, "CoreMessaging")
#pragma comment(lib, "ntdll")
#pragma comment(lib, "mfplat")
#pragma comment(lib, "mfreadwrite")
#pragma comment(lib, "mfuuid")
#pragma comment(lib, "evr")
#pragma comment(lib, "wmcodecdspuuid")
#pragma comment(lib, "ole32")
#pragma comment(lib, "oleaut32")
#pragma comment(lib, "uuid")
#pragma comment(lib, "shlwapi")
#pragma comment(lib, "shell32")
#pragma comment(lib, "user32")
#pragma comment(lib, "gdi32")
#pragma comment(lib, "avrt")
#pragma comment(lib, "winmm")
#pragma comment(lib, "wtsapi32")
#pragma comment(lib, "Synchronization")
#pragma comment(lib, "onecore")
#pragma comment(lib, "mmdevapi")
#pragma comment(lib, "ksuser")
#pragma comment(lib, "strmiids")

// All capture callbacks and GPU composition run on the same message-loop thread.
#define MAX_MONITORS 16
typedef struct { ScreenCapture Capture; HMONITOR Monitor; RECT Bounds; bool Seen; } Source;
static Source Sources[MAX_MONITORS];
static int SourceCount;
static RECT Desktop;
static ID3D11Device* Device;
static ID3D11DeviceContext* Context;
static ID3D11Texture2D* Canvas;
static ID3D11Texture2D* PreviewReadback;
static TexResize PreviewResize;
static Encoder Video;
static AudioCapture Audio;
static Config Settings;
static HANDLE StopEvent;
static HANDLE FrameTimer;
static uint64_t Frequency, NextFrame, NextStats, Frames, Dropped;
static DWORD Fps = 30;
static bool Ready, Running, WithAudio;
static const char* ErrorCode;
static LPCWSTR PreviewPath;

static uint64_t Now(void) { LARGE_INTEGER time; QueryPerformanceCounter(&time); return time.QuadPart; }
static void RecordError(const char* code) {
    if (!ErrorCode) {
        ErrorCode = code;
        printf("{\"event\":\"error\",\"code\":\"%s\"}\n", code);
        fflush(stdout);
    }
    SetEvent(StopEvent);
}

static BOOL CALLBACK FindMonitor(HMONITOR monitor, HDC dc, LPRECT rect, LPARAM all) {
    (void)dc; (void)rect;
    MONITORINFO info = { .cbSize = sizeof(info) };
    if (!GetMonitorInfoW(monitor, &info)) return TRUE;
    if (!all && !(info.dwFlags & MONITORINFOF_PRIMARY)) return TRUE;
    if (SourceCount == MAX_MONITORS) { RecordError("too-many-monitors"); return FALSE; }
    Source* source = &Sources[SourceCount++];
    source->Monitor = monitor;
    source->Bounds = info.rcMonitor;
    if (SourceCount == 1) Desktop = info.rcMonitor;
    else {
        Desktop.left = min(Desktop.left, info.rcMonitor.left);
        Desktop.top = min(Desktop.top, info.rcMonitor.top);
        Desktop.right = max(Desktop.right, info.rcMonitor.right);
        Desktop.bottom = max(Desktop.bottom, info.rcMonitor.bottom);
    }
    return TRUE;
}

static bool OnFrame(ScreenCapture* capture, ScreenCaptureFrame* frame) {
    if (!frame) { if (Running) RecordError("capture-closed"); return true; }
    Source* source = CONTAINING_RECORD(capture, Source, Capture);
    DWORD width = source->Bounds.right - source->Bounds.left;
    DWORD height = source->Bounds.bottom - source->Bounds.top;
    if ((DWORD)(frame->Rect.right - frame->Rect.left) != width || (DWORD)(frame->Rect.bottom - frame->Rect.top) != height) {
        RecordError("display-changed"); return false;
    }
    D3D11_BOX box = { frame->Rect.left, frame->Rect.top, 0, frame->Rect.right, frame->Rect.bottom, 1 };
    ID3D11DeviceContext_CopySubresourceRegion(Context, (ID3D11Resource*)Canvas, 0,
        source->Bounds.left - Desktop.left, source->Bounds.top - Desktop.top, 0,
        (ID3D11Resource*)frame->Texture, 0, &box);
    source->Seen = true;
    return true;
}

static void EncodeAudio(void) {
    if (!WithAudio || !Video.StartTime) return;
    AudioCaptureData data;
    while (AudioCapture_GetData(&Audio, &data, Video.StartTime)) {
        UINT32 count = (UINT32)data.Count;
        if (data.Time < Video.StartTime) {
            UINT32 skip = (UINT32)MUL_DIV_ROUND_UP(Video.StartTime - data.Time, Audio.Format->nSamplesPerSec, Frequency);
            if (skip >= count) count = 0;
            else {
                data.Time += (uint64_t)skip * Frequency / Audio.Format->nSamplesPerSec;
                count -= skip;
                if (data.Samples) data.Samples = (BYTE*)data.Samples + skip * Audio.Format->nBlockAlign;
            }
        }
        if (count) Encoder_NewSamples(&Video, data.Samples, count, data.Time, Frequency);
        AudioCapture_ReleaseData(&Audio, &data);
    }
}

static void Preview(void) {
    ID3D11DeviceContext_CopyResource(Context, (ID3D11Resource*)PreviewResize.InputTexture, (ID3D11Resource*)Canvas);
    TexResize_Dispatch(&PreviewResize, Context);
    ID3D11DeviceContext_CopyResource(Context, (ID3D11Resource*)PreviewReadback, (ID3D11Resource*)PreviewResize.OutputTexture);
    D3D11_MAPPED_SUBRESOURCE mapped;
    if (FAILED(ID3D11DeviceContext_Map(Context, (ID3D11Resource*)PreviewReadback, 0, D3D11_MAP_READ, 0, &mapped))) return;
    WCHAR temporary[32768];
    _snwprintf(temporary, _countof(temporary), L"%s.part", PreviewPath);
    HANDLE file = CreateFileW(temporary, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    bool saved = file != INVALID_HANDLE_VALUE;
    if (saved) {
        DWORD stride = PreviewResize.OutputWidth * 4;
        DWORD size = stride * PreviewResize.OutputHeight;
        BITMAPFILEHEADER header = { .bfType = 0x4d42, .bfSize = 54 + size, .bfOffBits = 54 };
        BITMAPINFOHEADER info = { .biSize = sizeof(info), .biWidth = PreviewResize.OutputWidth,
            .biHeight = -(LONG)PreviewResize.OutputHeight, .biPlanes = 1, .biBitCount = 32, .biSizeImage = size };
        DWORD written;
        saved = WriteFile(file, &header, sizeof(header), &written, NULL) && WriteFile(file, &info, sizeof(info), &written, NULL);
        for (DWORD row = 0; saved && row < PreviewResize.OutputHeight; row++)
            saved = WriteFile(file, (BYTE*)mapped.pData + row * mapped.RowPitch, stride, &written, NULL) && written == stride;
        CloseHandle(file);
    }
    ID3D11DeviceContext_Unmap(Context, (ID3D11Resource*)PreviewReadback, 0);
    if (saved && MoveFileExW(temporary, PreviewPath, MOVEFILE_REPLACE_EXISTING)) {
        puts("{\"event\":\"preview\"}"); fflush(stdout);
    }
}

static void Stats(const char* event, uint64_t time) {
    double elapsed = Video.StartTime ? (double)(time - Video.StartTime) / Frequency : 0;
    double seconds = Frames ? (double)(Video.VideoLastTime - Video.StartTime) / Frequency + 1.0 / Fps : 0;
    printf("{\"event\":\"%s\",\"frames\":%llu,\"dropped_frames\":%llu,\"elapsed\":%.6f,\"video_seconds\":%.6f}\n",
        event, (unsigned long long)Frames, (unsigned long long)Dropped, elapsed, seconds);
    fflush(stdout);
}

static void Tick(void) {
    if (!Running || WaitForSingleObject(StopEvent, 0) == WAIT_OBJECT_0) return;
    for (int index = 0; index < SourceCount; index++) if (!Sources[index].Seen) return;
    uint64_t time = Now();
    if (!NextFrame || time >= NextFrame) {
        RECT bounds = { 0, 0, Desktop.right - Desktop.left, Desktop.bottom - Desktop.top };
        if (Encoder_NewFrame(&Video, Canvas, bounds, time, Frequency)) Frames++;
        else Dropped++;
        // Keep wall-clock timestamps; never accelerate the video to compensate for dropped frames.
        if (!NextFrame) NextFrame = time;
        NextFrame += Frequency / Fps;
        if (time > NextFrame + Frequency / Fps) NextFrame = time + Frequency / Fps;
        if (!Ready && Frames) {
            Ready = true;
            printf("{\"event\":\"ready\",\"dimensions\":[%lu,%lu],\"source_dimensions\":[%ld,%ld],\"fps\":%lu,\"hardware\":%s,\"bitrate_kbps\":%lu}\n",
                Video.OutputWidth, Video.OutputHeight, Desktop.right - Desktop.left, Desktop.bottom - Desktop.top,
                Fps, Settings.HardwareEncoder ? "true" : "false", Settings.VideoBitrate);
            fflush(stdout);
        }
    }
    EncodeAudio();
    if (Ready && time >= NextStats) {
        Stats("stats", time);
        Preview();
        NextStats = time + Frequency;
    }
    HRESULT removed = ID3D11Device_GetDeviceRemovedReason(Device);
    if (FAILED(removed)) RecordError("gpu-lost");
}

static LRESULT CALLBACK WindowProc(HWND window, UINT message, WPARAM wparam, LPARAM lparam) {
    if (message == WM_DISPLAYCHANGE && Running) RecordError("display-changed");
    else if (message == WM_WTSSESSION_CHANGE && wparam == WTS_SESSION_LOCK && Running) RecordError("session-locked");
    else if (message == WM_POWERBROADCAST && wparam == PBT_APMSUSPEND && Running) RecordError("system-suspend");
    return DefWindowProcW(window, message, wparam, lparam);
}

// Required only by unused upstream configuration-dialog code.
void DisableHotKeys(void) {}
BOOL EnableHotKeys(void) { return TRUE; }

int wmain(int argc, WCHAR** argv) {
    setvbuf(stdout, NULL, _IONBF, 0);
    LPCWSTR output = NULL, eventName = NULL, encoder = L"auto";
    bool all = false, cursor = true;
    DWORD maxWidth = 1920, maxHeight = 1080, parentPid = 0;
    DWORD quality = 1;
    for (int index = 1; index + 1 < argc; index += 2) {
        LPCWSTR key = argv[index], value = argv[index + 1];
        if (!wcscmp(key, L"--output")) output = value;
        else if (!wcscmp(key, L"--stop-event")) eventName = value;
        else if (!wcscmp(key, L"--preview")) PreviewPath = value;
        else if (!wcscmp(key, L"--encoder")) encoder = value;
        else if (!wcscmp(key, L"--fps")) Fps = wcstoul(value, NULL, 10);
        else if (!wcscmp(key, L"--max-width")) maxWidth = wcstoul(value, NULL, 10);
        else if (!wcscmp(key, L"--max-height")) maxHeight = wcstoul(value, NULL, 10);
        else if (!wcscmp(key, L"--parent-pid")) parentPid = wcstoul(value, NULL, 10);
        else if (!wcscmp(key, L"--all-screens")) all = wcstoul(value, NULL, 10) != 0;
        else if (!wcscmp(key, L"--audio")) WithAudio = wcstoul(value, NULL, 10) != 0;
        else if (!wcscmp(key, L"--cursor")) cursor = wcstoul(value, NULL, 10) != 0;
        else if (!wcscmp(key, L"--quality")) quality = wcstoul(value, NULL, 10);
        else return 2;
    }
    if (!output || !eventName || !PreviewPath || !parentPid || Fps < 1 || Fps > 60 || quality > 2) return 2;
    StopEvent = OpenEventW(SYNCHRONIZE | EVENT_MODIFY_STATE, FALSE, eventName);
    HANDLE parent = OpenProcess(SYNCHRONIZE, FALSE, parentPid);
    if (!StopEvent || !parent) return 2;
    if (!ScreenCapture_IsSupported()) { RecordError("unsupported-windows"); return 2; }
    if (GetFileAttributesW(output) != INVALID_FILE_ATTRIBUTES) { RecordError("output-exists"); return 2; }
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    HR(CoInitializeEx(NULL, COINIT_APARTMENTTHREADED));
    EnumDisplayMonitors(NULL, NULL, FindMonitor, all);
    if (!SourceCount || ErrorCode) { RecordError("no-monitor"); return 2; }
    DWORD width = Desktop.right - Desktop.left, height = Desktop.bottom - Desktop.top;
    if (width > 16384 || height > 16384) { RecordError("desktop-too-large"); return 2; }
    LARGE_INTEGER freq; QueryPerformanceFrequency(&freq); Frequency = freq.QuadPart;
    HR(D3D11CreateDevice(NULL, D3D_DRIVER_TYPE_HARDWARE, NULL, D3D11_CREATE_DEVICE_BGRA_SUPPORT | D3D11_CREATE_DEVICE_VIDEO_SUPPORT,
        (D3D_FEATURE_LEVEL[]){ D3D_FEATURE_LEVEL_11_0 }, 1, D3D11_SDK_VERSION, &Device, NULL, &Context));
    D3D11_TEXTURE2D_DESC desc = { .Width = width, .Height = height, .MipLevels = 1, .ArraySize = 1,
        .Format = DXGI_FORMAT_B8G8R8A8_UNORM, .SampleDesc = { 1, 0 }, .BindFlags = D3D11_BIND_RENDER_TARGET };
    HR(ID3D11Device_CreateTexture2D(Device, &desc, NULL, &Canvas));
    ID3D11RenderTargetView* view;
    HR(ID3D11Device_CreateRenderTargetView(Device, (ID3D11Resource*)Canvas, NULL, &view));
    FLOAT black[] = { 0, 0, 0, 1 };
    ID3D11DeviceContext_ClearRenderTargetView(Context, view, black);
    ID3D11RenderTargetView_Release(view);
    for (int index = 0; index < SourceCount; index++) {
        // One dispatcher queue is shared by all monitors in this STA.
        ScreenCapture_Create(&Sources[index].Capture, index == 0 ? OnFrame : NULL, false);
        Sources[index].Capture.OnFrame = OnFrame;
        if (!ScreenCapture_CreateForMonitor(&Sources[index].Capture, Device, Sources[index].Monitor, NULL)) {
            RecordError("capture-create-failed"); return 2;
        }
    }
    DWORD previewWidth = 480, previewHeight = max(2, height * 480 / width);
    if (previewHeight > 270) { previewHeight = 270; previewWidth = max(2, width * 270 / height); }
    TexResize_Create(&PreviewResize, Device, width, height, previewWidth, previewHeight, true, D3D11_BIND_RENDER_TARGET);
    desc.Width = previewWidth; desc.Height = previewHeight; desc.Usage = D3D11_USAGE_STAGING;
    desc.BindFlags = 0; desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    HR(ID3D11Device_CreateTexture2D(Device, &desc, NULL, &PreviewReadback));
    Settings.HardwareEncoder = wcscmp(encoder, L"software") != 0;
    Settings.FragmentedOutput = TRUE;
    Settings.GammaCorrectResize = TRUE;
    Settings.ImprovedColorConversion = TRUE;
    Settings.VideoCodec = CONFIG_VIDEO_H264;
    Settings.VideoProfile = CONFIG_VIDEO_HIGH;
    Settings.VideoMaxWidth = maxWidth; Settings.VideoMaxHeight = maxHeight;
    double scale = 1;
    if (maxWidth && width > maxWidth) scale = (double)maxWidth / width;
    if (maxHeight && height * scale > maxHeight) scale = (double)maxHeight / height;
    double pixels = width * scale * height * scale;
    Settings.VideoBitrate = (DWORD)(pixels * Fps * (quality == 2 ? 0.24 : quality == 0 ? 0.08 : 0.14) / 1000);
    Settings.VideoBitrate = max(1500, min(80000, Settings.VideoBitrate));
    Settings.AudioCodec = CONFIG_AUDIO_AAC; Settings.AudioChannels = 2;
    Settings.AudioSamplerate = 48000; Settings.AudioBitrate = 128;
    Encoder_Init(&Video);
    EncoderConfig config = { .Width = width, .Height = height, .FramerateNum = Fps, .FramerateDen = 1, .Config = &Settings };
    if (WithAudio) {
        if (!AudioCapture_Start(&Audio, NULL)) { RecordError("audio-unavailable"); return 2; }
        config.AudioFormat = Audio.Format;
    }
    if (!Encoder_Start(&Video, Device, (LPWSTR)output, &config)) {
        if (!Settings.HardwareEncoder || wcscmp(encoder, L"auto")) { RecordError("encoder-unavailable"); return 2; }
        Settings.HardwareEncoder = FALSE;
        puts("{\"event\":\"warning\",\"code\":\"software-fallback\"}");
        if (!Encoder_Start(&Video, Device, (LPWSTR)output, &config)) { RecordError("encoder-unavailable"); return 2; }
    }
    WNDCLASSW cls = { .lpfnWndProc = WindowProc, .hInstance = GetModuleHandleW(NULL), .lpszClassName = L"NavTestDeskRecorder" };
    RegisterClassW(&cls);
    HWND window = CreateWindowW(cls.lpszClassName, L"", 0, 0, 0, 0, 0, NULL, NULL, cls.hInstance, NULL);
    WTSRegisterSessionNotification(window, NOTIFY_FOR_THIS_SESSION);
    timeBeginPeriod(1);
    SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED);
    Running = true;
    for (int index = 0; index < SourceCount; index++) ScreenCapture_Start(&Sources[index].Capture, cursor, true, false);
    FrameTimer = CreateWaitableTimerExW(NULL, NULL, CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, TIMER_ALL_ACCESS);
    if (!FrameTimer) FrameTimer = CreateWaitableTimerW(NULL, FALSE, NULL);
    if (!FrameTimer) { RecordError("wait-failed"); return 2; }
    LARGE_INTEGER due = { .QuadPart = -1 };
    SetWaitableTimer(FrameTimer, &due, 0, NULL, NULL, FALSE);
    HANDLE handles[] = { StopEvent, parent, FrameTimer };
    for (;;) {
        DWORD result = MsgWaitForMultipleObjects(3, handles, FALSE, 100, QS_ALLINPUT);
        if (result == WAIT_OBJECT_0 || result == WAIT_OBJECT_0 + 1) break;
        if (result == WAIT_FAILED) { RecordError("wait-failed"); break; }
        if (result == WAIT_OBJECT_0 + 2) {
            Tick();
            uint64_t now = Now();
            uint64_t ticks = NextFrame > now ? NextFrame - now : Frequency / 200;
            due.QuadPart = -(LONGLONG)max(1, ticks * MF_UNITS_PER_SECOND / Frequency);
            SetWaitableTimer(FrameTimer, &due, 0, NULL, NULL, FALSE);
        }
        MSG message;
        while (PeekMessageW(&message, NULL, 0, 0, PM_REMOVE)) { TranslateMessage(&message); DispatchMessageW(&message); }
        if (!Ready && Now() - NextStats > 20 * Frequency && NextStats) { RecordError("first-frame-timeout"); break; }
        if (!Ready && !NextStats) NextStats = Now();
    }
    Running = false;
    CancelWaitableTimer(FrameTimer);
    for (int index = SourceCount - 1; index >= 0; index--) ScreenCapture_Stop(&Sources[index].Capture);
    uint64_t end = Now();
    if (Ready) {
        RECT bounds = { 0, 0, width, height };
        if (end >= NextFrame && Encoder_NewFrame(&Video, Canvas, bounds, end, Frequency)) Frames++;
    }
    EncodeAudio();
    if (WithAudio) AudioCapture_Stop(&Audio);
    Encoder_Stop(&Video);
    Stats("completed", end);
    for (int index = SourceCount - 1; index >= 0; index--) ScreenCapture_Release(&Sources[index].Capture);
    TexResize_Release(&PreviewResize);
    ID3D11Texture2D_Release(PreviewReadback); ID3D11Texture2D_Release(Canvas);
    ID3D11DeviceContext_Release(Context); ID3D11Device_Release(Device);
    SetThreadExecutionState(ES_CONTINUOUS);
    timeEndPeriod(1);
    WTSUnRegisterSessionNotification(window); DestroyWindow(window);
    CloseHandle(FrameTimer); CloseHandle(parent); CloseHandle(StopEvent);
    MFShutdown(); CoUninitialize();
    return ErrorCode || !Frames ? 2 : 0;
}
