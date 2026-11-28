/*
 MediaTransferServer for TrollVNC-Plus
 Lightweight HTTP server for streaming file/photo/video transfers directly
 into iOS Photos (Camera Roll / custom Album) or Files directory.
*/

#import <Foundation/Foundation.h>

#ifdef __cplusplus
extern "C" {
#endif

void tvStartMediaTransferServer(NSString * _Nullable bindHost, int mediaPort, int vncPort);
void tvStopMediaTransferServer(void);

#ifdef __cplusplus
}
#endif
