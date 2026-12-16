// Synchronous, no-B-frame NVENC. The caller holds the WGC frame through UnlockBitstream.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <wrl/client.h>
#include <nvEncodeAPI.h>
#include <algorithm>
#include <cstring>
#include <memory>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {
void require(HRESULT hr) {
    if (FAILED(hr)) throw static_cast<int>(hr);
}

struct Converter {
    ComPtr<ID3D11DeviceContext> context;
    ComPtr<ID3D11VideoDevice> video;
    ComPtr<ID3D11VideoContext> processing;
    ComPtr<ID3D11VideoProcessorEnumerator> formats;
    ComPtr<ID3D11VideoProcessor> processor;
    ComPtr<ID3D11Texture2D> source, nv12;
    ComPtr<ID3D11VideoProcessorInputView> input;
    ComPtr<ID3D11VideoProcessorOutputView> output;
    ComPtr<ID3D11Query> done;

    Converter(ID3D11Device* device, unsigned width, unsigned height, unsigned fps) {
        device->GetImmediateContext(&context);
        require(device->QueryInterface(IID_PPV_ARGS(&video)));
        require(context.As(&processing));
        D3D11_VIDEO_PROCESSOR_CONTENT_DESC content = {};
        content.InputFrameFormat = D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
        content.InputWidth = content.OutputWidth = width;
        content.InputHeight = content.OutputHeight = height;
        content.InputFrameRate = content.OutputFrameRate = DXGI_RATIONAL{fps, 1};
        content.Usage = D3D11_VIDEO_USAGE_OPTIMAL_SPEED;
        require(video->CreateVideoProcessorEnumerator(&content, &formats));
        require(video->CreateVideoProcessor(formats.Get(), 0, &processor));
        processing->VideoProcessorSetStreamAutoProcessingMode(processor.Get(), 0, FALSE);
        processing->VideoProcessorSetStreamFrameFormat(processor.Get(), 0, content.InputFrameFormat);
        D3D11_VIDEO_PROCESSOR_COLOR_SPACE rgb = {}, yuv = {};
        rgb.Nominal_Range = D3D11_VIDEO_PROCESSOR_NOMINAL_RANGE_0_255;
        yuv.Nominal_Range = D3D11_VIDEO_PROCESSOR_NOMINAL_RANGE_16_235;
        processing->VideoProcessorSetStreamColorSpace(processor.Get(), 0, &rgb);
        processing->VideoProcessorSetOutputColorSpace(processor.Get(), &yuv);
        D3D11_TEXTURE2D_DESC desc = {};
        desc.Width = width;
        desc.Height = height;
        desc.MipLevels = desc.ArraySize = desc.SampleDesc.Count = 1;
        desc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.BindFlags = D3D11_BIND_RENDER_TARGET;
        require(device->CreateTexture2D(&desc, nullptr, &source));
        desc.Format = DXGI_FORMAT_NV12;
        require(device->CreateTexture2D(&desc, nullptr, &nv12));
        D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC in = {};
        in.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
        require(video->CreateVideoProcessorInputView(source.Get(), formats.Get(), &in, &input));
        D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC out = {};
        out.ViewDimension = D3D11_VPOV_DIMENSION_TEXTURE2D;
        require(video->CreateVideoProcessorOutputView(nv12.Get(), formats.Get(), &out, &output));
        D3D11_QUERY_DESC query = {D3D11_QUERY_EVENT, 0};
        require(device->CreateQuery(&query, &done));
    }

    ID3D11Texture2D* convert(ID3D11Texture2D* texture) {
        context->CopyResource(source.Get(), texture);
        D3D11_VIDEO_PROCESSOR_STREAM stream = {};
        stream.Enable = TRUE;
        stream.pInputSurface = input.Get();
        require(processing->VideoProcessorBlt(processor.Get(), output.Get(), 0, 1, &stream));
        context->End(done.Get());
        context->Flush();
        const auto deadline = GetTickCount64() + 100;
        HRESULT hr;
        while ((hr = context->GetData(done.Get(), nullptr, 0, D3D11_ASYNC_GETDATA_DONOTFLUSH)) == S_FALSE) {
            if (GetTickCount64() >= deadline) throw -6;
            SwitchToThread();
        }
        require(hr);
        return nv12.Get();
    }
};

struct Encoder {
    HMODULE library = nullptr;
    NV_ENCODE_API_FUNCTION_LIST api = {};
    void* session = nullptr;
    NV_ENC_OUTPUT_PTR output = nullptr;
    ComPtr<ID3D11Device> device;
    std::unique_ptr<Converter> converter;
    unsigned width, height;

    ~Encoder() {
        if (output) api.nvEncDestroyBitstreamBuffer(session, output);
        if (session) api.nvEncDestroyEncoder(session);
        if (library) FreeLibrary(library);
    }
};

void check(NVENCSTATUS rc) {
    if (rc != NV_ENC_SUCCESS) throw static_cast<int>(rc);
}

struct Input {
    Encoder& enc;
    NV_ENC_REGISTER_RESOURCE resource = {};
    NV_ENC_MAP_INPUT_RESOURCE mapping = {};
    ~Input() {
        if (mapping.mappedResource) enc.api.nvEncUnmapInputResource(enc.session, mapping.mappedResource);
        if (resource.registeredResource) enc.api.nvEncUnregisterResource(enc.session, resource.registeredResource);
    }
};
}

extern "C" __declspec(dllexport) int elink_open_ex(ID3D11Texture2D* texture, unsigned width,
        unsigned height, unsigned fps, unsigned bitrate, unsigned gop, int force_nv12, Encoder** result) noexcept {
    try {
        auto enc = std::make_unique<Encoder>();
        enc->width = width;
        enc->height = height;
        texture->GetDevice(&enc->device);
        enc->library = LoadLibraryExW(L"nvEncodeAPI64.dll", nullptr, LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (!enc->library) return -1;
        auto create = reinterpret_cast<decltype(&NvEncodeAPICreateInstance)>(
            GetProcAddress(enc->library, "NvEncodeAPICreateInstance"));
        if (!create) return -2;
        enc->api.version = NV_ENCODE_API_FUNCTION_LIST_VER;
        check(create(&enc->api));
        NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS open = {};
        open.version = NV_ENC_OPEN_ENCODE_SESSION_EX_PARAMS_VER;
        open.device = enc->device.Get();
        open.deviceType = NV_ENC_DEVICE_TYPE_DIRECTX;
        open.apiVersion = NVENCAPI_VERSION;
        check(enc->api.nvEncOpenEncodeSessionEx(&open, &enc->session));
        uint32_t count = 0;
        check(enc->api.nvEncGetInputFormatCount(enc->session, NV_ENC_CODEC_H264_GUID, &count));
        std::vector<NV_ENC_BUFFER_FORMAT> formats(count);
        check(enc->api.nvEncGetInputFormats(enc->session, NV_ENC_CODEC_H264_GUID, formats.data(), count, &count));
        if (force_nv12 || std::find(formats.begin(), formats.end(), NV_ENC_BUFFER_FORMAT_ARGB) == formats.end()) {
            if (std::find(formats.begin(), formats.end(), NV_ENC_BUFFER_FORMAT_NV12) == formats.end()) return -7;
            enc->converter = std::make_unique<Converter>(enc->device.Get(), width, height, fps);
        }
        NV_ENC_INITIALIZE_PARAMS init = {};
        init.version = NV_ENC_INITIALIZE_PARAMS_VER;
        init.encodeGUID = NV_ENC_CODEC_H264_GUID;
        init.presetGUID = NV_ENC_PRESET_P1_GUID;
        init.tuningInfo = NV_ENC_TUNING_INFO_ULTRA_LOW_LATENCY;
        init.encodeWidth = init.darWidth = width;
        init.encodeHeight = init.darHeight = height;
        init.frameRateNum = fps;
        init.frameRateDen = 1;
        init.enablePTD = 1;
        NV_ENC_PRESET_CONFIG preset = {};
        preset.version = NV_ENC_PRESET_CONFIG_VER;
        preset.presetCfg.version = NV_ENC_CONFIG_VER;
        check(enc->api.nvEncGetEncodePresetConfigEx(enc->session, init.encodeGUID, init.presetGUID,
                                                     init.tuningInfo, &preset));
        auto& config = preset.presetCfg;
        init.encodeConfig = &config;
        config.profileGUID = NV_ENC_H264_PROFILE_HIGH_GUID;
        config.gopLength = gop ? gop : NVENC_INFINITE_GOPLENGTH;
        config.frameIntervalP = 1;
        auto& h264 = config.encodeCodecConfig.h264Config;
        h264.repeatSPSPPS = 1;
        h264.idrPeriod = config.gopLength;
        h264.chromaFormatIDC = 1;
        auto& rc = config.rcParams;
        rc.rateControlMode = NV_ENC_PARAMS_RC_CBR;
        rc.averageBitRate = rc.maxBitRate = bitrate;
        rc.vbvBufferSize = std::max(300000u, 2 * bitrate / fps);
        rc.enableLookahead = 0;
        rc.zeroReorderDelay = 1;
        check(enc->api.nvEncInitializeEncoder(enc->session, &init));
        NV_ENC_CREATE_BITSTREAM_BUFFER buffer = {};
        buffer.version = NV_ENC_CREATE_BITSTREAM_BUFFER_VER;
        check(enc->api.nvEncCreateBitstreamBuffer(enc->session, &buffer));
        enc->output = buffer.bitstreamBuffer;
        *result = enc.release();
        return 0;
    } catch (int error) { return error; } catch (...) { return -3; }
}

extern "C" __declspec(dllexport) int elink_encode(Encoder* enc, ID3D11Texture2D* texture,
        uint64_t pts, int idr, void* dest, unsigned capacity, unsigned* size, int* key) noexcept {
    try {
        ComPtr<ID3D11Device> device;
        texture->GetDevice(&device);
        D3D11_TEXTURE2D_DESC desc;
        texture->GetDesc(&desc);
        if (device.Get() != enc->device.Get() || desc.Width != enc->width || desc.Height != enc->height ||
            desc.Format != DXGI_FORMAT_B8G8R8A8_UNORM) return -4;
        Input input{*enc};
        auto& reg = input.resource;
        reg.version = NV_ENC_REGISTER_RESOURCE_VER;
        reg.resourceType = NV_ENC_INPUT_RESOURCE_TYPE_DIRECTX;
        reg.resourceToRegister = enc->converter ? enc->converter->convert(texture) : texture;
        reg.width = desc.Width;
        reg.height = desc.Height;
        reg.bufferFormat = enc->converter ? NV_ENC_BUFFER_FORMAT_NV12 : NV_ENC_BUFFER_FORMAT_ARGB;
        check(enc->api.nvEncRegisterResource(enc->session, &reg));
        auto& map = input.mapping;
        map.version = NV_ENC_MAP_INPUT_RESOURCE_VER;
        map.registeredResource = reg.registeredResource;
        check(enc->api.nvEncMapInputResource(enc->session, &map));
        NV_ENC_PIC_PARAMS pic = {};
        pic.version = NV_ENC_PIC_PARAMS_VER;
        pic.inputWidth = desc.Width;
        pic.inputHeight = desc.Height;
        pic.inputTimeStamp = pts;
        pic.inputBuffer = map.mappedResource;
        pic.bufferFmt = map.mappedBufferFmt;
        pic.outputBitstream = enc->output;
        pic.pictureStruct = NV_ENC_PIC_STRUCT_FRAME;
        if (idr) pic.encodePicFlags = NV_ENC_PIC_FLAG_FORCEIDR | NV_ENC_PIC_FLAG_OUTPUT_SPSPPS;
        check(enc->api.nvEncEncodePicture(enc->session, &pic));
        NV_ENC_LOCK_BITSTREAM lock = {};
        lock.version = NV_ENC_LOCK_BITSTREAM_VER;
        lock.outputBitstream = enc->output;
        check(enc->api.nvEncLockBitstream(enc->session, &lock));
        *size = lock.bitstreamSizeInBytes;
        *key = lock.pictureType == NV_ENC_PIC_TYPE_IDR;
        if (*size <= capacity) std::memcpy(dest, lock.bitstreamBufferPtr, *size);
        check(enc->api.nvEncUnlockBitstream(enc->session, enc->output));
        return *size && *size <= capacity ? 0 : -5;
    } catch (int error) { return error; } catch (...) { return -3; }
}

extern "C" __declspec(dllexport) void elink_close(Encoder* enc) noexcept { delete enc; }

extern "C" __declspec(dllexport) int elink_nv12(Encoder* enc) noexcept {
    return enc->converter != nullptr;
}
