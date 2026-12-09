#ifndef FastStreamServer_h
#define FastStreamServer_h

#import <CoreVideo/CoreVideo.h>
#import <Foundation/Foundation.h>

NS_ASSUME_NONNULL_BEGIN

typedef void (^TVFastPointerCallback)(int mask, int lastMask, int x, int y, int fbW, int fbH);
typedef void (^TVFastKeyCallback)(BOOL down, uint32_t keysym);
typedef void (^TVFastLifecycleCallback)(void);

void tvStartFastStreamServers(NSString *_Nullable bindHost,
                              int inputPort,
                              int streamPort,
                              TVFastPointerCallback pointerCb,
                              TVFastKeyCallback keyCb,
                              TVFastLifecycleCallback lifecycleCb,
                              TVFastLifecycleCallback forceFrameCb);

void tvStopFastStreamServers(void);
BOOL tvFastStreamHasVideoClients(void);
void tvFastStreamEncodePixelBuffer(CVPixelBufferRef pixelBuffer, int rotQ);
void tvFastStreamRequestKeyframe(void);

NS_ASSUME_NONNULL_END

#endif /* FastStreamServer_h */
