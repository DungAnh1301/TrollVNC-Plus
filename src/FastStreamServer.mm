#if !__has_feature(objc_arc)
#error This file must be compiled with ARC.
#endif

#import "FastStreamServer.h"
#import "Logging.h"

#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <VideoToolbox/VideoToolbox.h>

#import <arpa/inet.h>
#import <errno.h>
#import <netinet/in.h>
#import <netinet/tcp.h>
#import <sys/socket.h>
#import <unistd.h>

#import <atomic>
#import <mutex>
#import <vector>

static int gInputListenFD = -1;
static int gVideoListenFD = -1;
static dispatch_source_t gInputAcceptSrc = nil;
static dispatch_source_t gVideoAcceptSrc = nil;
static dispatch_queue_t gInputQueue = nil;
static dispatch_queue_t gVideoAcceptQueue = nil;
static dispatch_queue_t gEncodeQueue = nil;

static TVFastPointerCallback gPointerCb = nil;
static TVFastKeyCallback gKeyCb = nil;
static TVFastLifecycleCallback gLifecycleCb = nil;
static TVFastLifecycleCallback gForceFrameCb = nil;

static std::mutex gVideoClientsMutex;
static std::vector<int> gVideoClients;
static std::atomic<int> gVideoClientCount(0);
static std::atomic<bool> gForceKeyframe(false);

static VTCompressionSessionRef gVTSession = NULL;
static int gVTEncWidth = 0;
static int gVTEncHeight = 0;
static std::atomic<int> gVTBitrateKbps(12000); // 3000=SD, 6000=HD, 12000=Full HD, 20000=Ultra HD
static int gVTSessionKbps = 0;
static CFAbsoluteTime gVTSessionStartTime = 0;
static int64_t gVTLastPtsMs = -1;
static std::atomic<uint64_t> gSettleGen(0);
static std::atomic<bool> gIsSettleCapture(false);

static void configureClientSocket(int fd, int sndBufBytes, int timeoutSec) {
    int yes = 1;
    setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof(yes));
#ifdef SO_NOSIGPIPE
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &yes, sizeof(yes));
#endif
    if (sndBufBytes > 0) {
        setsockopt(fd, SOL_SOCKET, SO_SNDBUF, &sndBufBytes, sizeof(sndBufBytes));
    }
    if (timeoutSec > 0) {
        struct timeval tv;
        tv.tv_sec = timeoutSec;
        tv.tv_usec = 0;
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    }
}

static int createListenSocket(NSString *_Nullable bindHost, int port) {
    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0)
        return -1;
    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)port);
    if (bindHost.length > 0 && inet_pton(AF_INET, bindHost.UTF8String, &addr.sin_addr) == 1) {
        // bound to requested host
    } else {
        addr.sin_addr.s_addr = htonl(INADDR_ANY);
    }
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return -1;
    }
    if (listen(fd, 16) != 0) {
        close(fd);
        return -1;
    }
    return fd;
}

static BOOL sendAllFD(int fd, const uint8_t *buf, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, buf + sent, len - sent, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return NO;
        }
        if (n == 0)
            return NO;
        sent += (size_t)n;
    }
    return YES;
}

static BOOL recvExactFD(int fd, uint8_t *buf, size_t len) {
    size_t got = 0;
    while (got < len) {
        ssize_t n = recv(fd, buf + got, len - got, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            return NO;
        }
        if (n == 0)
            return NO;
        got += (size_t)n;
    }
    return YES;
}

#pragma mark - VideoToolbox H.264 Encoder (Port 5912)

static void broadcastH264Packet(int width, int height, uint8_t flags, const uint8_t *data, size_t len) {
    if (!data || len == 0)
        return;

    uint8_t hdr[13];
    hdr[0] = 'H';
    hdr[1] = '2';
    hdr[2] = '6';
    hdr[3] = '4';
    hdr[4] = (uint8_t)((width >> 8) & 0xFF);
    hdr[5] = (uint8_t)(width & 0xFF);
    hdr[6] = (uint8_t)((height >> 8) & 0xFF);
    hdr[7] = (uint8_t)(height & 0xFF);
    hdr[8] = flags;
    uint32_t plen = (uint32_t)len;
    hdr[9] = (uint8_t)((plen >> 24) & 0xFF);
    hdr[10] = (uint8_t)((plen >> 16) & 0xFF);
    hdr[11] = (uint8_t)((plen >> 8) & 0xFF);
    hdr[12] = (uint8_t)(plen & 0xFF);

    bool removedAny = false;
    {
        std::lock_guard<std::mutex> lock(gVideoClientsMutex);
        auto it = gVideoClients.begin();
        while (it != gVideoClients.end()) {
            int cfd = *it;
            if (!sendAllFD(cfd, hdr, sizeof(hdr)) || !sendAllFD(cfd, data, len)) {
                close(cfd);
                it = gVideoClients.erase(it);
                removedAny = true;
            } else {
                ++it;
            }
        }
        gVideoClientCount.store((int)gVideoClients.size(), std::memory_order_relaxed);
    }

    if (removedAny && gLifecycleCb) {
        dispatch_async(dispatch_get_main_queue(), gLifecycleCb);
    }
}

static void vtOutputCallback(void *outputCallbackRefCon,
                             void *sourceFrameRefCon,
                             OSStatus status,
                             VTEncodeInfoFlags infoFlags,
                             CMSampleBufferRef sampleBuffer) {
    (void)outputCallbackRefCon;
    (void)infoFlags;
    if (status != noErr || !sampleBuffer || !CMSampleBufferDataIsReady(sampleBuffer))
        return;
    if (gVideoClientCount.load(std::memory_order_relaxed) <= 0)
        return;

    int rotQ = (int)((uintptr_t)sourceFrameRefCon & 3);
    BOOL isKeyframe = NO;
    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (attachments && CFArrayGetCount(attachments) > 0) {
        CFDictionaryRef dict = (CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
        if (dict) {
            CFBooleanRef notSync = (CFBooleanRef)CFDictionaryGetValue(dict, kCMSampleAttachmentKey_NotSync);
            isKeyframe = (notSync == NULL || !CFBooleanGetValue(notSync));
        }
    }

    std::vector<uint8_t> annexB;
    annexB.reserve(65536);
    static const uint8_t sc[4] = {0, 0, 0, 1};

    if (isKeyframe) {
        CMFormatDescriptionRef fmt = CMSampleBufferGetFormatDescription(sampleBuffer);
        if (fmt) {
            const uint8_t *sps = NULL;
            const uint8_t *pps = NULL;
            size_t spsLen = 0;
            size_t ppsLen = 0;
            if (CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, 0, &sps, &spsLen, NULL, NULL) == noErr &&
                CMVideoFormatDescriptionGetH264ParameterSetAtIndex(fmt, 1, &pps, &ppsLen, NULL, NULL) == noErr &&
                sps && pps && spsLen > 0 && ppsLen > 0) {
                annexB.insert(annexB.end(), sc, sc + 4);
                annexB.insert(annexB.end(), sps, sps + spsLen);
                annexB.insert(annexB.end(), sc, sc + 4);
                annexB.insert(annexB.end(), pps, pps + ppsLen);
            }
        }
    }

    CMBlockBufferRef blockBuf = CMSampleBufferGetDataBuffer(sampleBuffer);
    if (!blockBuf)
        return;
    size_t totalLen = 0;
    char *dataPtr = NULL;
    if (CMBlockBufferGetDataPointer(blockBuf, 0, NULL, &totalLen, &dataPtr) != kCMBlockBufferNoErr || !dataPtr)
        return;

    size_t offset = 0;
    while (offset + 4 <= totalLen) {
        uint32_t naluLen = 0;
        memcpy(&naluLen, dataPtr + offset, 4);
        naluLen = ntohl(naluLen);
        offset += 4;
        if (naluLen == 0 || offset + naluLen > totalLen)
            break;
        annexB.insert(annexB.end(), sc, sc + 4);
        annexB.insert(annexB.end(), (const uint8_t *)dataPtr + offset, (const uint8_t *)dataPtr + offset + naluLen);
        offset += naluLen;
    }

    if (annexB.empty())
        return;

    uint8_t flags = (isKeyframe ? 1 : 0) | (uint8_t)((rotQ & 3) << 2);
    broadcastH264Packet(gVTEncWidth, gVTEncHeight, flags, annexB.data(), annexB.size());
}

static void destroyVTSession(void) {
    if (gVTSession) {
        VTCompressionSessionInvalidate(gVTSession);
        CFRelease(gVTSession);
        gVTSession = NULL;
    }
    gVTEncWidth = 0;
    gVTEncHeight = 0;
}

static int avgBitrateBpsForPresetKbps(int kbps) {
    if (kbps <= 3500)
        return 4000000;  // SD: 4 Mbps
    if (kbps <= 7500)
        return 8000000;  // HD: 8 Mbps
    if (kbps <= 15000)
        return 16000000; // Full HD: 16 Mbps
    return 25000000;     // Ultra HD: 25 Mbps
}

static int maxQPForPresetKbps(int kbps) {
    if (kbps <= 3500)
        return 32; // SD
    if (kbps <= 7500)
        return 26; // HD
    if (kbps <= 15000)
        return 20; // Full HD (crisp text)
    return 14;     // Ultra HD (near-lossless)
}

static BOOL ensureVTSession(int width, int height) {
    // VideoToolbox H.264 requires even dimensions
    int encW = width & ~1;
    int encH = height & ~1;
    if (encW <= 0 || encH <= 0)
        return NO;
    int targetKbps = gVTBitrateKbps.load(std::memory_order_relaxed);
    if (gVTSession && gVTEncWidth == encW && gVTEncHeight == encH && gVTSessionKbps == targetKbps)
        return YES;

    destroyVTSession();

    OSStatus st = VTCompressionSessionCreate(kCFAllocatorDefault,
                                             encW,
                                             encH,
                                             kCMVideoCodecType_H264,
                                             NULL,
                                             NULL,
                                             NULL,
                                             vtOutputCallback,
                                             NULL,
                                             &gVTSession);
    if (st != noErr || !gVTSession) {
        TVLog(@"FastStream: VTCompressionSessionCreate(%dx%d) failed: %d", encW, encH, (int)st);
        gVTSession = NULL;
        return NO;
    }

    VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_RealTime, kCFBooleanTrue);
    VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_AllowFrameReordering, kCFBooleanFalse);
    VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_ProfileLevel, kVTProfileLevel_H264_High_AutoLevel);

    // Hardware H.264 on iOS ignores kVTCompressionPropertyKey_Quality in RealTime mode,
    // and strict 1s DataRateLimits starves keyframes down to QP 51.
    // Use explicit AverageBitRate + hardware MaxAllowedFrameQP ceiling (iOS 15+) instead.
    int avgBps = avgBitrateBpsForPresetKbps(targetKbps);
    OSStatus brSt = noErr;
    CFNumberRef brRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &avgBps);
    if (brRef) {
        brSt = VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_AverageBitRate, brRef);
        CFRelease(brRef);
    }

    int maxQP = maxQPForPresetKbps(targetKbps);
    OSStatus qpSt = noErr;
    CFNumberRef qpRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &maxQP);
    if (qpRef) {
        qpSt = VTSessionSetProperty(gVTSession, CFSTR("MaxAllowedFrameQP"), qpRef);
        CFRelease(qpRef);
    }

    int maxKeyInterval = 120;
    CFNumberRef kiRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &maxKeyInterval);
    if (kiRef) {
        VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_MaxKeyFrameInterval, kiRef);
        CFRelease(kiRef);
    }

    double maxKeyDur = 4.0;
    CFNumberRef kdRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberDoubleType, &maxKeyDur);
    if (kdRef) {
        VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, kdRef);
        CFRelease(kdRef);
    }

    int expectedFps = 30;
    CFNumberRef fpsRef = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &expectedFps);
    if (fpsRef) {
        VTSessionSetProperty(gVTSession, kVTCompressionPropertyKey_ExpectedFrameRate, fpsRef);
        CFRelease(fpsRef);
    }

    VTCompressionSessionPrepareToEncodeFrames(gVTSession);
    gVTEncWidth = encW;
    gVTEncHeight = encH;
    gVTSessionKbps = targetKbps;
    gVTSessionStartTime = CFAbsoluteTimeGetCurrent();
    gVTLastPtsMs = -1;
    gForceKeyframe.store(true, std::memory_order_relaxed);
    TVLog(@"FastStream: H.264 High ready (%dx%d avg=%dMbps[st=%d] maxQP=%d[st=%d])",
          encW, encH, avgBps / 1000000, (int)brSt, maxQP, (int)qpSt);
    return YES;
}

static void applyLiveBitrateKbps(int kbps) {
    if (kbps < 1000)
        kbps = 1000;
    if (kbps > 30000)
        kbps = 30000;
    gVTBitrateKbps.store(kbps, std::memory_order_relaxed);
    // Recreate session cleanly on next frame so Quality + DataRateLimits take full effect immediately
    gForceKeyframe.store(true, std::memory_order_relaxed);
    if (gForceFrameCb) {
        dispatch_async(dispatch_get_main_queue(), gForceFrameCb);
    }
}

void tvFastStreamEncodePixelBuffer(CVPixelBufferRef pixelBuffer, int rotQ) {
    if (!pixelBuffer || gVideoClientCount.load(std::memory_order_relaxed) <= 0 || !gEncodeQueue)
        return;

    int w = (int)CVPixelBufferGetWidth(pixelBuffer);
    int h = (int)CVPixelBufferGetHeight(pixelBuffer);
    CVPixelBufferRetain(pixelBuffer);

    BOOL fromSettle = gIsSettleCapture.exchange(false, std::memory_order_relaxed);
    uint64_t myGen = gSettleGen.fetch_add(1, std::memory_order_relaxed) + 1;

    dispatch_async(gEncodeQueue, ^{
        @autoreleasepool {
            if (gVideoClientCount.load(std::memory_order_relaxed) > 0 && ensureVTSession(w, h)) {
                // Monotonic relative PTS (ms from session start) so VideoToolbox rate control stays accurate
                int64_t ptsMs = (int64_t)((CFAbsoluteTimeGetCurrent() - gVTSessionStartTime) * 1000.0);
                if (ptsMs <= gVTLastPtsMs)
                    ptsMs = gVTLastPtsMs + 1;
                gVTLastPtsMs = ptsMs;
                CMTime pts = CMTimeMake(ptsMs, 1000);
                CFDictionaryRef frameProps = NULL;
                if (gForceKeyframe.exchange(false, std::memory_order_relaxed)) {
                    const void *keys[1] = {kVTEncodeFrameOptionKey_ForceKeyFrame};
                    const void *vals[1] = {kCFBooleanTrue};
                    frameProps = CFDictionaryCreate(kCFAllocatorDefault, keys, vals, 1,
                                                    &kCFTypeDictionaryKeyCallBacks,
                                                    &kCFTypeDictionaryValueCallBacks);
                }
                OSStatus encSt = VTCompressionSessionEncodeFrame(gVTSession,
                                                                 pixelBuffer,
                                                                 pts,
                                                                 kCMTimeInvalid,
                                                                 frameProps,
                                                                 (void *)(uintptr_t)(rotQ & 3),
                                                                 NULL);
                if (encSt != noErr) {
                    // iOS invalidates hardware VTCompressionSession after screen lock / respring (-12903).
                    // Tear down, recreate immediately, and retry once with a fresh IDR keyframe.
                    TVLog(@"FastStream: VTCompressionSessionEncodeFrame failed (%d) — recreating session", (int)encSt);
                    destroyVTSession();
                    if (ensureVTSession(w, h)) {
                        gForceKeyframe.store(false, std::memory_order_relaxed);
                        const void *k2[1] = {kVTEncodeFrameOptionKey_ForceKeyFrame};
                        const void *v2[1] = {kCFBooleanTrue};
                        CFDictionaryRef retryProps = CFDictionaryCreate(kCFAllocatorDefault, k2, v2, 1,
                                                                        &kCFTypeDictionaryKeyCallBacks,
                                                                        &kCFTypeDictionaryValueCallBacks);
                        VTCompressionSessionEncodeFrame(gVTSession,
                                                        pixelBuffer,
                                                        CMTimeMake(1, 1000),
                                                        kCMTimeInvalid,
                                                        retryProps,
                                                        (void *)(uintptr_t)(rotQ & 3),
                                                        NULL);
                        if (retryProps)
                            CFRelease(retryProps);
                    }
                }
                if (frameProps)
                    CFRelease(frameProps);
            }
            CVPixelBufferRelease(pixelBuffer);
        }
    });

    // One-shot 250ms settle refinement: only armed by real screen updates (never re-armed by itself -> drops cleanly to 0 FPS when idle)
    if (!fromSettle) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(250 * NSEC_PER_MSEC)), dispatch_get_main_queue(), ^{
            if (gSettleGen.load(std::memory_order_relaxed) == myGen && gVideoClientCount.load(std::memory_order_relaxed) > 0) {
                gIsSettleCapture.store(true, std::memory_order_relaxed);
                gForceKeyframe.store(true, std::memory_order_relaxed);
                if (gForceFrameCb)
                    gForceFrameCb();
            }
        });
    }
}

void tvFastStreamRequestKeyframe(void) {
    gForceKeyframe.store(true, std::memory_order_relaxed);
    if (gForceFrameCb) {
        dispatch_async(dispatch_get_main_queue(), gForceFrameCb);
    }
}

BOOL tvFastStreamHasVideoClients(void) {
    return gVideoClientCount.load(std::memory_order_relaxed) > 0;
}

#pragma mark - Dedicated Input Server (Port 5911)

static void handleInputClient(int cfd) {
    configureClientSocket(cfd, 65536, 0);
    int lastMask = 0;
    uint8_t op = 0;

    while (recvExactFD(cfd, &op, 1)) {
        if (op == 0x01) {
            // PointerEvent: [mask(1), x(2 BE), y(2 BE), fbW(2 BE), fbH(2 BE)] = 9 bytes
            uint8_t p[9];
            if (!recvExactFD(cfd, p, sizeof(p)))
                break;
            int mask = p[0];
            int x = ((int)p[1] << 8) | p[2];
            int y = ((int)p[3] << 8) | p[4];
            int fbW = ((int)p[5] << 8) | p[6];
            int fbH = ((int)p[7] << 8) | p[8];
            if (gPointerCb) {
                gPointerCb(mask, lastMask, x, y, fbW, fbH);
            }
            lastMask = mask;
        } else if (op == 0x02) {
            // KeyEvent: [down(1), keysym(4 BE)] = 5 bytes
            uint8_t k[5];
            if (!recvExactFD(cfd, k, sizeof(k)))
                break;
            BOOL down = (k[0] != 0);
            uint32_t ks = ((uint32_t)k[1] << 24) | ((uint32_t)k[2] << 16) | ((uint32_t)k[3] << 8) | k[4];
            if (gKeyCb) {
                gKeyCb(down, ks);
            }
        } else if (op == 0x03) {
            // Request immediate H.264 IDR keyframe
            tvFastStreamRequestKeyframe();
        } else if (op == 0x04) {
            // Live H.264 Bitrate update: [kbps(4 BE)]
            uint8_t b[4];
            if (!recvExactFD(cfd, b, sizeof(b)))
                break;
            uint32_t kbps = ((uint32_t)b[0] << 24) | ((uint32_t)b[1] << 16) | ((uint32_t)b[2] << 8) | b[3];
            applyLiveBitrateKbps((int)kbps);
        } else {
            break;
        }
    }

    if (lastMask != 0 && gPointerCb) {
        gPointerCb(0, lastMask, 0, 0, 1, 1);
    }
    close(cfd);
}

#pragma mark - Lifecycle

void tvStartFastStreamServers(NSString *_Nullable bindHost,
                              int inputPort,
                              int streamPort,
                              TVFastPointerCallback pointerCb,
                              TVFastKeyCallback keyCb,
                              TVFastLifecycleCallback lifecycleCb,
                              TVFastLifecycleCallback forceFrameCb) {
    gPointerCb = [pointerCb copy];
    gKeyCb = [keyCb copy];
    gLifecycleCb = [lifecycleCb copy];
    gForceFrameCb = [forceFrameCb copy];

    gInputQueue = dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_HIGH, 0);
    gVideoAcceptQueue = dispatch_queue_create("com.fakeremote.h264.accept", DISPATCH_QUEUE_SERIAL);
    gEncodeQueue = dispatch_queue_create("com.fakeremote.h264.encode", DISPATCH_QUEUE_SERIAL);

    // 1. Dedicated Input TCP Server (5911)
    gInputListenFD = createListenSocket(bindHost, inputPort);
    if (gInputListenFD >= 0) {
        gInputAcceptSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)gInputListenFD, 0, gInputQueue);
        dispatch_source_set_event_handler(gInputAcceptSrc, ^{
            struct sockaddr_in cli;
            socklen_t clen = sizeof(cli);
            int cfd = accept(gInputListenFD, (struct sockaddr *)&cli, &clen);
            if (cfd >= 0) {
                dispatch_async(gInputQueue, ^{
                    handleInputClient(cfd);
                });
            }
        });
        dispatch_resume(gInputAcceptSrc);
        TVLog(@"FastInput server listening on port %d", inputPort);
    } else {
        TVLog(@"FastInput failed to bind port %d (errno=%d)", inputPort, errno);
    }

    // 2. H.264 VideoToolbox Stream TCP Server (5912)
    gVideoListenFD = createListenSocket(bindHost, streamPort);
    if (gVideoListenFD >= 0) {
        gVideoAcceptSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)gVideoListenFD, 0, gVideoAcceptQueue);
        dispatch_source_set_event_handler(gVideoAcceptSrc, ^{
            struct sockaddr_in cli;
            socklen_t clen = sizeof(cli);
            int cfd = accept(gVideoListenFD, (struct sockaddr *)&cli, &clen);
            if (cfd >= 0) {
                configureClientSocket(cfd, 512 * 1024, 2);
                {
                    std::lock_guard<std::mutex> lock(gVideoClientsMutex);
                    gVideoClients.push_back(cfd);
                    gVideoClientCount.store((int)gVideoClients.size(), std::memory_order_relaxed);
                }
                gForceKeyframe.store(true, std::memory_order_relaxed);
                TVLog(@"H264Stream client connected (active=%d)", gVideoClientCount.load(std::memory_order_relaxed));
                if (gLifecycleCb) {
                    dispatch_async(dispatch_get_main_queue(), gLifecycleCb);
                }
                if (gForceFrameCb) {
                    dispatch_async(dispatch_get_main_queue(), gForceFrameCb);
                }
            }
        });
        dispatch_resume(gVideoAcceptSrc);
        TVLog(@"H264Stream server listening on port %d", streamPort);
    } else {
        TVLog(@"H264Stream failed to bind port %d (errno=%d)", streamPort, errno);
    }
}

void tvStopFastStreamServers(void) {
    if (gInputAcceptSrc) {
        dispatch_source_cancel(gInputAcceptSrc);
        gInputAcceptSrc = nil;
    }
    if (gVideoAcceptSrc) {
        dispatch_source_cancel(gVideoAcceptSrc);
        gVideoAcceptSrc = nil;
    }
    if (gInputListenFD >= 0) {
        close(gInputListenFD);
        gInputListenFD = -1;
    }
    if (gVideoListenFD >= 0) {
        close(gVideoListenFD);
        gVideoListenFD = -1;
    }
    {
        std::lock_guard<std::mutex> lock(gVideoClientsMutex);
        for (int fd : gVideoClients)
            close(fd);
        gVideoClients.clear();
        gVideoClientCount.store(0, std::memory_order_relaxed);
    }
    if (gEncodeQueue) {
        dispatch_sync(gEncodeQueue, ^{
            destroyVTSession();
        });
    }
}
