/*
 MediaTransferServer for TrollVNC-Plus
 Lightweight POSIX-socket HTTP server for streaming file/photo/video transfers
 directly into iOS Photos (Camera Roll / custom Album) or Files directory.
*/

#if !__has_feature(objc_arc)
#error This file must be compiled with ARC (-fobjc-arc).
#endif

#import "MediaTransferServer.h"
#import "ClipboardManager.h"

#import <Foundation/Foundation.h>
#import <Photos/Photos.h>
#import <UIKit/UIKit.h>

#import <arpa/inet.h>
#import <errno.h>
#import <fcntl.h>
#import <ifaddrs.h>
#import <net/if.h>
#import <netinet/in.h>
#import <sys/socket.h>
#import <sys/stat.h>
#import <sys/utsname.h>
#import <unistd.h>

static int gMediaListenFD = -1;
static dispatch_source_t gMediaAcceptSource = nil;
static dispatch_queue_t gMediaQueue = nil;
static dispatch_semaphore_t gMediaConnSem = nil;
static int gMediaPort = 5910;
static int gMediaVncPort = 5901;
static NSInteger gCachedClipChangeCount = -1;
static NSString *gCachedClipText = @"";

static NSString *const kFallbackDownloadsDir = @"/var/mobile/Media/Downloads/fakeRemote";
static NSString *const kTempDir = @"/var/mobile/Library/Caches/TrollVNCPlus";

#pragma mark - Helpers

static void ensureDir(NSString *path) {
    NSFileManager *fm = [NSFileManager defaultManager];
    if (![fm fileExistsAtPath:path]) {
        [fm createDirectoryAtPath:path withIntermediateDirectories:YES attributes:nil error:nil];
    }
    if (getuid() == 0) {
        chown(path.fileSystemRepresentation, 501, 501);
        chmod(path.fileSystemRepresentation, 0755);
    }
}

static NSString *resolveDownloadsDir(void) {
    static NSString *sCachedDir = nil;
    NSFileManager *fm = [NSFileManager defaultManager];
    if (sCachedDir.length > 0 && [fm fileExistsAtPath:[sCachedDir stringByDeletingLastPathComponent]]) {
        ensureDir(sCachedDir);
        return sCachedDir;
    }

    NSString *appGroupRoot = @"/private/var/mobile/Containers/Shared/AppGroup";
    NSArray<NSString *> *uuids = [fm contentsOfDirectoryAtPath:appGroupRoot error:nil] ?: @[];
    for (NSString *uuid in uuids) {
        NSString *groupDir = [appGroupRoot stringByAppendingPathComponent:uuid];
        NSString *metaPath = [groupDir stringByAppendingPathComponent:@".com.apple.mobile_container_manager.metadata.plist"];
        NSDictionary *meta = [NSDictionary dictionaryWithContentsOfFile:metaPath];
        if (![meta isKindOfClass:[NSDictionary class]]) {
            continue;
        }
        NSString *ident = meta[@"MCMMetadataIdentifier"];
        if ([ident isKindOfClass:[NSString class]] && [ident isEqualToString:@"group.com.apple.FileProvider.LocalStorage"]) {
            NSString *fpStorage = [groupDir stringByAppendingPathComponent:@"File Provider Storage"];
            NSString *dlRoot = [fpStorage stringByAppendingPathComponent:@"Downloads"];
            ensureDir(dlRoot);
            NSString *fakeRemoteDir = [dlRoot stringByAppendingPathComponent:@"fakeRemote"];
            ensureDir(fakeRemoteDir);
            sCachedDir = fakeRemoteDir;
            return sCachedDir;
        }
    }

    ensureDir(kFallbackDownloadsDir);
    return kFallbackDownloadsDir;
}

static NSString *sanitizeFilename(NSString *name) {
    if (!name || name.length == 0) {
        return @"upload.bin";
    }
    NSString *base = [name lastPathComponent];
    NSCharacterSet *bad = [NSCharacterSet characterSetWithCharactersInString:@"/\\:\0\r\n"];
    base = [[base componentsSeparatedByCharactersInSet:bad] componentsJoinedByString:@"_"];
    if (base.length == 0 || [base isEqualToString:@"."] || [base isEqualToString:@".."]) {
        return @"upload.bin";
    }
    return base;
}

static BOOL isImageExtension(NSString *ext) {
    static NSSet<NSString *> *sExts = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        sExts = [NSSet setWithArray:@[ @"jpg", @"jpeg", @"png", @"heic", @"heif", @"gif", @"webp", @"bmp", @"tif", @"tiff" ]];
    });
    return [sExts containsObject:ext.lowercaseString];
}

static BOOL isVideoExtension(NSString *ext) {
    static NSSet<NSString *> *sExts = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        sExts = [NSSet setWithArray:@[ @"mp4", @"mov", @"m4v" ]];
    });
    return [sExts containsObject:ext.lowercaseString];
}

static NSString *urlDecode(NSString *str) {
    NSString *plusFixed = [str stringByReplacingOccurrencesOfString:@"+" withString:@" "];
    return [plusFixed stringByRemovingPercentEncoding] ?: plusFixed;
}

static NSDictionary<NSString *, NSString *> *parseQueryString(NSString *query) {
    NSMutableDictionary<NSString *, NSString *> *dict = [NSMutableDictionary dictionary];
    if (!query || query.length == 0)
        return dict;
    for (NSString *pair in [query componentsSeparatedByString:@"&"]) {
        NSRange eq = [pair rangeOfString:@"="];
        if (eq.location == NSNotFound) {
            NSString *k = urlDecode(pair);
            if (k.length > 0)
                dict[k] = @"";
        } else {
            NSString *k = urlDecode([pair substringToIndex:eq.location]);
            NSString *v = urlDecode([pair substringFromIndex:eq.location + 1]);
            if (k.length > 0)
                dict[k] = v;
        }
    }
    return dict;
}

static BOOL sendAll(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = send(fd, p + sent, len - sent, 0);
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

static void sendJSONResponse(int fd, int statusCode, NSString *statusText, NSDictionary *obj) {
    NSData *body = [NSJSONSerialization dataWithJSONObject:obj ?: @{} options:0 error:nil] ?: [NSData data];
    NSString *header = [NSString stringWithFormat:
        @"HTTP/1.1 %d %@\r\n"
         "Content-Type: application/json; charset=utf-8\r\n"
         "Content-Length: %lu\r\n"
         "Access-Control-Allow-Origin: *\r\n"
         "Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n"
         "Access-Control-Allow-Headers: Content-Type, X-Filename\r\n"
         "Connection: close\r\n\r\n",
        statusCode, statusText, (unsigned long)body.length];
    NSData *hdrData = [header dataUsingEncoding:NSUTF8StringEncoding];
    sendAll(fd, hdrData.bytes, hdrData.length);
    if (body.length > 0) {
        sendAll(fd, body.bytes, body.length);
    }
}

static void sendFileResponse(int fd, NSString *filePath, NSString *downloadName) {
    struct stat st;
    if (stat(filePath.fileSystemRepresentation, &st) != 0 || !S_ISREG(st.st_mode)) {
        sendJSONResponse(fd, 404, @"Not Found", @{@"ok" : @NO, @"error" : @"File not found"});
        return;
    }

    int fileFD = open(filePath.fileSystemRepresentation, O_RDONLY);
    if (fileFD < 0) {
        sendJSONResponse(fd, 500, @"Internal Server Error", @{@"ok" : @NO, @"error" : @"Cannot open file"});
        return;
    }

    NSString *safeName = sanitizeFilename(downloadName ?: filePath.lastPathComponent);
    NSString *header = [NSString stringWithFormat:
        @"HTTP/1.1 200 OK\r\n"
         "Content-Type: application/octet-stream\r\n"
         "Content-Length: %lld\r\n"
         "Content-Disposition: attachment; filename=\"%@\"\r\n"
         "Access-Control-Allow-Origin: *\r\n"
         "Connection: close\r\n\r\n",
        (long long)st.st_size, safeName];
    NSData *hdrData = [header dataUsingEncoding:NSUTF8StringEncoding];
    if (sendAll(fd, hdrData.bytes, hdrData.length)) {
        uint8_t buf[65536];
        while (1) {
            ssize_t r = read(fileFD, buf, sizeof(buf));
            if (r <= 0)
                break;
            if (!sendAll(fd, buf, (size_t)r))
                break;
        }
    }
    close(fileFD);
}

#pragma mark - Photos Saving

static PHAssetCollection *findAlbumByTitle(NSString *title) {
    if (!title || title.length == 0)
        return nil;
    PHFetchOptions *opts = [[PHFetchOptions alloc] init];
    opts.predicate = [NSPredicate predicateWithFormat:@"title = %@", title];
    PHFetchResult<PHAssetCollection *> *res =
        [PHAssetCollection fetchAssetCollectionsWithType:PHAssetCollectionTypeAlbum
                                                 subtype:PHAssetCollectionSubtypeAny
                                                 options:opts];
    return res.firstObject;
}

static BOOL saveFileToPhotos(NSString *filePath, BOOL isVideo, NSString *albumName, NSError **outError) {
    NSURL *fileURL = [NSURL fileURLWithPath:filePath];
    PHAssetCollection *existingAlbum = findAlbumByTitle(albumName);

    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    __block BOOL success = NO;
    __block NSError *saveErr = nil;

    [[PHPhotoLibrary sharedPhotoLibrary] performChanges:^{
        PHAssetChangeRequest *assetReq = nil;
        if (isVideo) {
            assetReq = [PHAssetChangeRequest creationRequestForAssetFromVideoAtFileURL:fileURL];
        } else {
            assetReq = [PHAssetChangeRequest creationRequestForAssetFromImageAtFileURL:fileURL];
        }
        PHObjectPlaceholder *placeholder = assetReq.placeholderForCreatedAsset;
        if (placeholder && albumName.length > 0) {
            if (existingAlbum) {
                PHAssetCollectionChangeRequest *albumReq =
                    [PHAssetCollectionChangeRequest changeRequestForAssetCollection:existingAlbum];
                [albumReq addAssets:@[ placeholder ]];
            } else {
                PHAssetCollectionChangeRequest *newAlbumReq =
                    [PHAssetCollectionChangeRequest creationRequestForAssetCollectionWithTitle:albumName];
                [newAlbumReq addAssets:@[ placeholder ]];
            }
        }
    } completionHandler:^(BOOL ok, NSError * _Nullable error) {
        success = ok;
        saveErr = error;
        dispatch_semaphore_signal(sem);
    }];

    dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(120 * NSEC_PER_SEC)));
    if (outError) {
        *outError = saveErr;
    }
    return success;
}

#pragma mark - Request Handlers

static void handlePing(int fd) {
    NSInteger authStatus = (NSInteger)[PHPhotoLibrary authorizationStatus];
    NSString *devName = [UIDevice currentDevice].name ?: @"";
    NSString *iosVer = [UIDevice currentDevice].systemVersion ?: @"";
    struct utsname u;
    memset(&u, 0, sizeof(u));
    uname(&u);
    NSString *hwModel = [NSString stringWithUTF8String:u.machine] ?: @"";
    sendJSONResponse(fd, 200, @"OK", @{
        @"ok" : @YES,
        @"service" : @"TrollVNC-Plus",
        @"vncPort" : @(gMediaVncPort),
        @"mediaPort" : @(gMediaPort),
        @"photosAuth" : @(authStatus),
        @"filesDir" : resolveDownloadsDir(),
        @"uid" : @(getuid()),
        @"deviceName" : devName,
        @"model" : hwModel,
        @"iosVersion" : iosVer,
        @"h264" : @YES,
        @"inputPort" : @(5911),
        @"streamPort" : @(5912),
    });
}

static NSString *gVpnLastIfIP = @"";
static CFAbsoluteTime gVpnLastFetchTime = 0;
static BOOL gVpnFetching = NO;
static NSString *gVpnPubIP = @"";
static NSString *gVpnCountryCode = @"";
static NSString *gVpnCountry = @"";
static NSString *gVpnRegion = @"";
static NSString *gVpnCity = @"";
static NSString *gVpnISP = @"";

static NSString *tvCurrentVPNInterfaceIP(void) {
    struct ifaddrs *addrs = NULL;
    if (getifaddrs(&addrs) != 0 || !addrs)
        return @"";
    NSString *foundIP = @"";
    for (struct ifaddrs *cur = addrs; cur != NULL; cur = cur->ifa_next) {
        if (!cur->ifa_addr || !cur->ifa_name)
            continue;
        if (!(cur->ifa_flags & IFF_UP) || (cur->ifa_flags & IFF_LOOPBACK))
            continue;
        if (cur->ifa_addr->sa_family != AF_INET)
            continue;
        NSString *ifName = [NSString stringWithUTF8String:cur->ifa_name];
        if (!([ifName hasPrefix:@"utun"] || [ifName hasPrefix:@"ipsec"] || [ifName hasPrefix:@"ppp"]))
            continue;
        char ipBuf[INET_ADDRSTRLEN] = {0};
        struct sockaddr_in *sin = (struct sockaddr_in *)cur->ifa_addr;
        if (inet_ntop(AF_INET, &sin->sin_addr, ipBuf, sizeof(ipBuf))) {
            NSString *ipStr = [NSString stringWithUTF8String:ipBuf];
            if (ipStr.length > 0 && ![ipStr hasPrefix:@"127."] && ![ipStr hasPrefix:@"169.254."]) {
                foundIP = ipStr;
                break;
            }
        }
    }
    freeifaddrs(addrs);
    return foundIP;
}

static BOOL tvApplyGeoIPJson(NSDictionary *j, BOOL isIpInfo) {
    if (![j isKindOfClass:[NSDictionary class]])
        return NO;
    if (!isIpInfo) {
        id okVal = j[@"success"];
        if (okVal && [okVal respondsToSelector:@selector(boolValue)] && ![okVal boolValue])
            return NO;
        NSString *cc = [j[@"country_code"] isKindOfClass:[NSString class]] ? j[@"country_code"] : @"";
        if (cc.length == 0)
            return NO;
        gVpnPubIP = [j[@"ip"] isKindOfClass:[NSString class]] ? j[@"ip"] : @"";
        gVpnCountryCode = cc;
        gVpnCountry = [j[@"country"] isKindOfClass:[NSString class]] ? j[@"country"] : cc;
        gVpnRegion = [j[@"region_code"] isKindOfClass:[NSString class]] ? j[@"region_code"] : @"";
        gVpnCity = [j[@"city"] isKindOfClass:[NSString class]] ? j[@"city"] : @"";
        NSDictionary *conn = [j[@"connection"] isKindOfClass:[NSDictionary class]] ? j[@"connection"] : nil;
        gVpnISP = (conn && [conn[@"isp"] isKindOfClass:[NSString class]]) ? conn[@"isp"] : @"";
        gVpnLastFetchTime = CFAbsoluteTimeGetCurrent();
        return YES;
    } else {
        NSString *cc = [j[@"country"] isKindOfClass:[NSString class]] ? j[@"country"] : @"";
        if (cc.length == 0)
            return NO;
        gVpnPubIP = [j[@"ip"] isKindOfClass:[NSString class]] ? j[@"ip"] : @"";
        gVpnCountryCode = cc;
        gVpnCountry = cc;
        gVpnRegion = [j[@"region"] isKindOfClass:[NSString class]] ? j[@"region"] : @"";
        gVpnCity = [j[@"city"] isKindOfClass:[NSString class]] ? j[@"city"] : @"";
        gVpnISP = [j[@"org"] isKindOfClass:[NSString class]] ? j[@"org"] : @"";
        gVpnLastFetchTime = CFAbsoluteTimeGetCurrent();
        return YES;
    }
}

static void tvRefreshVpnGeoIPIfNeeded(BOOL force, NSString *vpnIfIP) {
    static dispatch_queue_t sVpnQueue = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        sVpnQueue = dispatch_queue_create("com.fakeremote.vpngeo", DISPATCH_QUEUE_SERIAL);
    });
    dispatch_async(sVpnQueue, ^{
        CFAbsoluteTime now = CFAbsoluteTimeGetCurrent();
        BOOL ifaceChanged = ![vpnIfIP isEqualToString:gVpnLastIfIP];
        if (gVpnFetching)
            return;
        if (!force && !ifaceChanged && gVpnCountryCode.length > 0 && (now - gVpnLastFetchTime) < 90.0)
            return;
        if (ifaceChanged) {
            // Clear stale location immediately when VPN toggles or switches server
            gVpnLastIfIP = [vpnIfIP copy];
            gVpnPubIP = @"";
            gVpnCountryCode = @"";
            gVpnCountry = @"";
            gVpnRegion = @"";
            gVpnCity = @"";
            gVpnISP = @"";
        }
        gVpnFetching = YES;

        NSURLSessionConfiguration *cfg = [NSURLSessionConfiguration ephemeralSessionConfiguration];
        cfg.timeoutIntervalForRequest = 4.5;
        cfg.timeoutIntervalForResource = 6.0;
        NSURLSession *sess = [NSURLSession sessionWithConfiguration:cfg];

        // Primary: HTTPS ipwho.is (bypasses iOS ATS which blocks plain http://); fallback: HTTPS ipinfo.io
        NSMutableURLRequest *req1 = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:@"https://ipwho.is/"]];
        [req1 setValue:@"curl/8.0" forHTTPHeaderField:@"User-Agent"];
        NSURLSessionDataTask *t1 = [sess dataTaskWithRequest:req1
                                           completionHandler:^(NSData *data, NSURLResponse *resp, NSError *err) {
                                               (void)resp;
                                               __block BOOL parsed = NO;
                                               if (!err && data.length > 0) {
                                                   NSDictionary *j = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
                                                   dispatch_sync(sVpnQueue, ^{
                                                       parsed = tvApplyGeoIPJson(j, NO);
                                                   });
                                               }
                                               if (parsed) {
                                                   dispatch_async(sVpnQueue, ^{ gVpnFetching = NO; });
                                                   [sess finishTasksAndInvalidate];
                                                   return;
                                               }
                                               // Fallback to HTTPS ipinfo.io/json
                                               NSMutableURLRequest *req2 = [NSMutableURLRequest requestWithURL:[NSURL URLWithString:@"https://ipinfo.io/json"]];
                                               [req2 setValue:@"curl/8.0" forHTTPHeaderField:@"User-Agent"];
                                               NSURLSessionDataTask *t2 = [sess dataTaskWithRequest:req2
                                                                                  completionHandler:^(NSData *d2, NSURLResponse *r2, NSError *e2) {
                                                                                      (void)r2;
                                                                                      dispatch_async(sVpnQueue, ^{
                                                                                          if (!e2 && d2.length > 0) {
                                                                                              NSDictionary *j2 = [NSJSONSerialization JSONObjectWithData:d2 options:0 error:nil];
                                                                                              tvApplyGeoIPJson(j2, YES);
                                                                                          }
                                                                                          gVpnFetching = NO;
                                                                                      });
                                                                                      [sess finishTasksAndInvalidate];
                                                                                  }];
                                               [t2 resume];
                                           }];
        [t1 resume];
    });
}

static void handleGetRRS(int fd, NSDictionary<NSString *, NSString *> *query) {
    NSString *plistPath = @"/private/var/mobile/Library/Preferences/com.ienthach.XoaInfoConfig.plist";
    NSDictionary *cfg = [NSDictionary dictionaryWithContentsOfFile:plistPath];
    NSString *lastRRS = @"";
    NSString *fakeSaleName = @"";
    NSString *fakeModel = @"";
    NSString *fakeVersion = @"";
    if ([cfg isKindOfClass:[NSDictionary class]]) {
        id val = cfg[@"LastRestoreRRS"];
        if ([val isKindOfClass:[NSString class]]) {
            lastRRS = [val stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        }
        id sn = cfg[@"fakeSaleName"];
        if ([sn isKindOfClass:[NSString class]]) {
            fakeSaleName = [sn stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        }
        id fm = cfg[@"fakeModel"];
        if ([fm isKindOfClass:[NSString class]]) {
            fakeModel = [fm stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        }
        id fv = cfg[@"fakeVersion"];
        if ([fv isKindOfClass:[NSString class]]) {
            fakeVersion = [fv stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        }
    }
    NSString *noteName = @"";
    if (lastRRS.length > 0) {
        NSString *ghichuPath = [[@"/private/var/mobile/Media/XoaInfo" stringByAppendingPathComponent:lastRRS]
            stringByAppendingPathComponent:@"GhiChu"];
        NSString *ghichu = [NSString stringWithContentsOfFile:ghichuPath encoding:NSUTF8StringEncoding error:nil];
        if (ghichu.length > 0) {
            NSArray<NSString *> *lines = [ghichu componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]];
            if (lines.count > 0) {
                noteName = [lines[0] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
            }
        }
    }
    NSString *display = noteName.length > 0 ? noteName : (lastRRS.length > 0 ? lastRRS : @"");

    NSString *vpnIfIP = tvCurrentVPNInterfaceIP();
    BOOL forceVpn = [query[@"refresh_vpn"] isEqualToString:@"1"];
    tvRefreshVpnGeoIPIfNeeded(forceVpn, vpnIfIP);

    sendJSONResponse(fd, 200, @"OK", @{
        @"ok" : @YES,
        @"hasConfig" : @(cfg != nil),
        @"rrsId" : lastRRS,
        @"rrsName" : noteName,
        @"display" : display,
        @"fakeSaleName" : fakeSaleName,
        @"fakeModel" : fakeModel,
        @"fakeVersion" : fakeVersion,
        @"vpnOn" : @(vpnIfIP.length > 0),
        @"vpnIfIp" : vpnIfIP ?: @"",
        @"vpnIp" : gVpnPubIP ?: @"",
        @"vpnCountryCode" : gVpnCountryCode ?: @"",
        @"vpnCountry" : gVpnCountry ?: @"",
        @"vpnRegion" : gVpnRegion ?: @"",
        @"vpnCity" : gVpnCity ?: @"",
        @"vpnIsp" : gVpnISP ?: @"",
    });
}

static void handleListAlbums(int fd) {
    NSMutableArray<NSString *> *albums = [NSMutableArray array];
    PHFetchResult<PHAssetCollection *> *res =
        [PHAssetCollection fetchAssetCollectionsWithType:PHAssetCollectionTypeAlbum
                                                 subtype:PHAssetCollectionSubtypeAlbumRegular
                                                 options:nil];
    [res enumerateObjectsUsingBlock:^(PHAssetCollection *col, NSUInteger idx, BOOL *stop) {
        if (col.localizedTitle.length > 0) {
            [albums addObject:col.localizedTitle];
        }
    }];
    sendJSONResponse(fd, 200, @"OK", @{@"ok" : @YES, @"albums" : albums});
}

static void handleListFiles(int fd) {
    NSString *downloadsDir = resolveDownloadsDir();
    NSFileManager *fm = [NSFileManager defaultManager];
    NSArray<NSString *> *items = [fm contentsOfDirectoryAtPath:downloadsDir error:nil] ?: @[];
    NSMutableArray<NSDictionary *> *files = [NSMutableArray array];
    for (NSString *name in items) {
        if ([name hasPrefix:@"."])
            continue;
        NSString *full = [downloadsDir stringByAppendingPathComponent:name];
        NSDictionary *attrs = [fm attributesOfItemAtPath:full error:nil];
        if (![attrs[NSFileType] isEqualToString:NSFileTypeRegular])
            continue;
        NSNumber *size = attrs[NSFileSize] ?: @0;
        NSDate *mtime = attrs[NSFileModificationDate];
        [files addObject:@{
            @"name" : name,
            @"size" : size,
            @"mtime" : @(mtime ? (long long)[mtime timeIntervalSince1970] : 0),
        }];
    }
    sendJSONResponse(fd, 200, @"OK", @{@"ok" : @YES, @"dir" : downloadsDir, @"files" : files});
}

static void handleDownloadFile(int fd, NSDictionary<NSString *, NSString *> *query) {
    NSString *name = sanitizeFilename(query[@"name"]);
    NSString *full = [resolveDownloadsDir() stringByAppendingPathComponent:name];
    sendFileResponse(fd, full, name);
}

static void handleListPhotos(int fd, NSDictionary<NSString *, NSString *> *query) {
    NSInteger limit = [query[@"limit"] integerValue];
    if (limit <= 0)
        limit = 30;
    if (limit > 200)
        limit = 200;

    PHFetchOptions *opts = [[PHFetchOptions alloc] init];
    opts.sortDescriptors = @[ [NSSortDescriptor sortDescriptorWithKey:@"creationDate" ascending:NO] ];
    opts.fetchLimit = (NSUInteger)limit;

    PHFetchResult<PHAsset *> *assets = [PHAsset fetchAssetsWithOptions:opts];
    NSMutableArray<NSDictionary *> *list = [NSMutableArray array];
    [assets enumerateObjectsUsingBlock:^(PHAsset *asset, NSUInteger idx, BOOL *stop) {
        NSArray<PHAssetResource *> *resources = [PHAssetResource assetResourcesForAsset:asset];
        NSString *filename = resources.firstObject.originalFilename ?: @"asset";
        NSString *mediaType = (asset.mediaType == PHAssetMediaTypeVideo) ? @"video" : @"image";
        [list addObject:@{
            @"id" : asset.localIdentifier ?: @"",
            @"filename" : filename,
            @"type" : mediaType,
            @"width" : @(asset.pixelWidth),
            @"height" : @(asset.pixelHeight),
            @"duration" : @(asset.duration),
            @"created" : @(asset.creationDate ? (long long)[asset.creationDate timeIntervalSince1970] : 0),
        }];
    }];
    sendJSONResponse(fd, 200, @"OK", @{@"ok" : @YES, @"photos" : list});
}

static void handleDownloadPhoto(int fd, NSDictionary<NSString *, NSString *> *query) {
    NSString *assetId = query[@"id"];
    if (!assetId || assetId.length == 0) {
        sendJSONResponse(fd, 400, @"Bad Request", @{@"ok" : @NO, @"error" : @"Missing id"});
        return;
    }

    PHFetchResult<PHAsset *> *res = [PHAsset fetchAssetsWithLocalIdentifiers:@[ assetId ] options:nil];
    PHAsset *asset = res.firstObject;
    if (!asset) {
        sendJSONResponse(fd, 404, @"Not Found", @{@"ok" : @NO, @"error" : @"Photo not found"});
        return;
    }

    NSArray<PHAssetResource *> *resources = [PHAssetResource assetResourcesForAsset:asset];
    PHAssetResource *targetRes = nil;
    for (PHAssetResource *r in resources) {
        if (asset.mediaType == PHAssetMediaTypeVideo && r.type == PHAssetResourceTypeVideo) {
            targetRes = r;
            break;
        }
        if (asset.mediaType == PHAssetMediaTypeImage && r.type == PHAssetResourceTypePhoto) {
            targetRes = r;
            break;
        }
    }
    if (!targetRes)
        targetRes = resources.firstObject;
    if (!targetRes) {
        sendJSONResponse(fd, 404, @"Not Found", @{@"ok" : @NO, @"error" : @"No asset resource"});
        return;
    }

    ensureDir(kTempDir);
    NSString *fname = sanitizeFilename(targetRes.originalFilename ?: @"media.bin");
    NSString *tmpPath = [kTempDir stringByAppendingPathComponent:
        [NSString stringWithFormat:@"export_%@_%@", [[NSUUID UUID] UUIDString], fname]];
    NSURL *tmpURL = [NSURL fileURLWithPath:tmpPath];

    PHAssetResourceRequestOptions *reqOpts = [[PHAssetResourceRequestOptions alloc] init];
    reqOpts.networkAccessAllowed = YES;

    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    __block NSError *exportErr = nil;
    [[PHAssetResourceManager defaultManager] writeDataForAssetResource:targetRes
                                                                toFile:tmpURL
                                                               options:reqOpts
                                                     completionHandler:^(NSError * _Nullable error) {
        exportErr = error;
        dispatch_semaphore_signal(sem);
    }];
    dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(120 * NSEC_PER_SEC)));

    if (exportErr) {
        [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
        sendJSONResponse(fd, 500, @"Internal Server Error",
                         @{@"ok" : @NO, @"error" : exportErr.localizedDescription ?: @"Export failed"});
        return;
    }

    sendFileResponse(fd, tmpPath, fname);
    [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
}

static void handleGetClipboard(int fd) {
    // Non-blocking with 1.5s timeout + changeCount cache: ONLY read pb.string when user actually copies (0ms IPC when idle)
    __block NSString *text = gCachedClipText ?: @"";
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_main_queue(), ^{
        UIPasteboard *pb = [UIPasteboard generalPasteboard];
        NSInteger cc = pb.changeCount;
        if (cc != gCachedClipChangeCount) {
            gCachedClipChangeCount = cc;
            gCachedClipText = [pb.string copy] ?: @"";
        }
        text = gCachedClipText ?: @"";
        dispatch_semaphore_signal(sem);
    });
    dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(1.5 * NSEC_PER_SEC)));
    sendJSONResponse(fd, 200, @"OK", @{@"ok" : @YES, @"text" : text});
}

static void handleSetClipboard(int fd,
                               NSDictionary<NSString *, NSString *> *headers,
                               const uint8_t *initialBody,
                               size_t initialBodyLen) {
    long long contentLength = [headers[@"content-length"] longLongValue];
    if (contentLength < 0 || contentLength > 4 * 1024 * 1024) {
        sendJSONResponse(fd, 400, @"Bad Request", @{@"ok" : @NO, @"error" : @"Invalid clipboard size"});
        return;
    }

    NSMutableData *buf = [NSMutableData dataWithCapacity:(NSUInteger)contentLength];
    if (initialBodyLen > 0) {
        size_t take = (size_t)MIN((long long)initialBodyLen, contentLength);
        [buf appendBytes:initialBody length:take];
    }
    uint8_t tmp[16384];
    while ((long long)buf.length < contentLength) {
        size_t want = (size_t)MIN((long long)sizeof(tmp), contentLength - (long long)buf.length);
        ssize_t n = recv(fd, tmp, want, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        if (n == 0)
            break;
        [buf appendBytes:tmp length:(NSUInteger)n];
    }

    NSString *text = [[NSString alloc] initWithData:buf encoding:NSUTF8StringEncoding] ?: @"";
    __block NSInteger finalCC = -1;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    dispatch_async(dispatch_get_main_queue(), ^{
        [[ClipboardManager sharedManager] setStringFromRemote:text];
        UIPasteboard *pb = [UIPasteboard pasteboardWithName:UIPasteboardNameGeneral create:YES] ?: [UIPasteboard generalPasteboard];
        finalCC = pb.changeCount;
        gCachedClipText = [text copy];
        gCachedClipChangeCount = finalCC;
        dispatch_semaphore_signal(sem);
    });
    dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.0 * NSEC_PER_SEC)));
    NSString *spoofStatus = [[ClipboardManager sharedManager] lastSpoofStatus] ?: @"none";
    sendJSONResponse(fd, 200, @"OK", @{@"ok" : @YES, @"length" : @(text.length), @"changeCount" : @(finalCC), @"spoof" : spoofStatus});
}

static void handleUpload(int fd,
                         NSDictionary<NSString *, NSString *> *query,
                         NSDictionary<NSString *, NSString *> *headers,
                         const uint8_t *initialBody,
                         size_t initialBodyLen) {
    NSString *contentLenStr = headers[@"content-length"];
    if (!contentLenStr) {
        sendJSONResponse(fd, 411, @"Length Required", @{@"ok" : @NO, @"error" : @"Missing Content-Length"});
        return;
    }
    long long contentLength = [contentLenStr longLongValue];
    if (contentLength <= 0) {
        sendJSONResponse(fd, 400, @"Bad Request", @{@"ok" : @NO, @"error" : @"Empty upload"});
        return;
    }

    NSString *rawName = query[@"filename"] ?: headers[@"x-filename"] ?: @"upload.bin";
    NSString *filename = sanitizeFilename(rawName);
    NSString *target = (query[@"target"] ?: @"auto").lowercaseString;
    NSString *album = query[@"album"] ?: @"";

    ensureDir(kTempDir);
    NSString *tmpPath = [kTempDir stringByAppendingPathComponent:
        [NSString stringWithFormat:@"upload_%@_%@", [[NSUUID UUID] UUIDString], filename]];

    int outFD = open(tmpPath.fileSystemRepresentation, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (outFD < 0) {
        sendJSONResponse(fd, 500, @"Internal Server Error", @{@"ok" : @NO, @"error" : @"Cannot create temp file"});
        return;
    }

    long long received = 0;
    BOOL writeOK = YES;
    if (initialBodyLen > 0) {
        size_t toWrite = (size_t)MIN((long long)initialBodyLen, contentLength);
        if (write(outFD, initialBody, toWrite) != (ssize_t)toWrite) {
            writeOK = NO;
        }
        received += (long long)toWrite;
    }

    uint8_t buf[65536];
    while (writeOK && received < contentLength) {
        size_t want = (size_t)MIN((long long)sizeof(buf), contentLength - received);
        ssize_t n = recv(fd, buf, want, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            writeOK = NO;
            break;
        }
        if (n == 0) {
            writeOK = NO;
            break;
        }
        ssize_t w = write(outFD, buf, (size_t)n);
        if (w != n) {
            writeOK = NO;
            break;
        }
        received += n;
    }
    close(outFD);

    if (!writeOK || received < contentLength) {
        [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
        sendJSONResponse(fd, 400, @"Bad Request", @{@"ok" : @NO, @"error" : @"Incomplete upload stream"});
        return;
    }

    NSString *ext = filename.pathExtension.lowercaseString;
    BOOL isImg = isImageExtension(ext);
    BOOL isVid = isVideoExtension(ext);
    BOOL wantPhotos = [target isEqualToString:@"photos"] || ([target isEqualToString:@"auto"] && (isImg || isVid));

    if (wantPhotos) {
        if (!isImg && !isVid) {
            [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
            sendJSONResponse(fd, 415, @"Unsupported Media Type", @{
                @"ok" : @NO,
                @"error" : [NSString stringWithFormat:@"Extension .%@ is not supported by iOS Photos (use jpg/png/heic/mp4/mov)", ext]
            });
            return;
        }
        NSError *err = nil;
        BOOL saved = saveFileToPhotos(tmpPath, isVid, album, &err);
        [[NSFileManager defaultManager] removeItemAtPath:tmpPath error:nil];
        if (!saved) {
            sendJSONResponse(fd, 500, @"Internal Server Error", @{
                @"ok" : @NO,
                @"error" : err.localizedDescription ?: @"PHPhotoLibrary save failed"
            });
            return;
        }
        sendJSONResponse(fd, 200, @"OK", @{
            @"ok" : @YES,
            @"savedTo" : @"photos",
            @"mediaType" : isVid ? @"video" : @"image",
            @"album" : album,
            @"filename" : filename,
            @"bytes" : @(received),
        });
        return;
    }

    // Save to On My iPhone -> Downloads -> fakeRemote (Files app LocalStorage)
    NSString *downloadsDir = resolveDownloadsDir();
    NSFileManager *fm = [NSFileManager defaultManager];
    NSString *destPath = [downloadsDir stringByAppendingPathComponent:filename];
    if ([fm fileExistsAtPath:destPath]) {
        NSString *stem = filename.stringByDeletingPathExtension;
        NSString *stamp = [NSString stringWithFormat:@"%lld", (long long)[[NSDate date] timeIntervalSince1970]];
        NSString *newName = ext.length > 0 ? [NSString stringWithFormat:@"%@_%@.%@", stem, stamp, ext]
                                           : [NSString stringWithFormat:@"%@_%@", stem, stamp];
        destPath = [downloadsDir stringByAppendingPathComponent:newName];
    }

    NSError *moveErr = nil;
    if (![fm moveItemAtPath:tmpPath toPath:destPath error:&moveErr]) {
        [fm removeItemAtPath:tmpPath error:nil];
        sendJSONResponse(fd, 500, @"Internal Server Error", @{
            @"ok" : @NO,
            @"error" : moveErr.localizedDescription ?: @"Failed to move file"
        });
        return;
    }
    if (getuid() == 0) {
        chown(destPath.fileSystemRepresentation, 501, 501);
        chmod(destPath.fileSystemRepresentation, 0644);
    }

    sendJSONResponse(fd, 200, @"OK", @{
        @"ok" : @YES,
        @"savedTo" : @"files",
        @"path" : destPath,
        @"filename" : destPath.lastPathComponent,
        @"bytes" : @(received),
    });
}

#pragma mark - Connection Loop

static void handleClientConnection(int cfd) {
    @autoreleasepool {
        int noSigPipe = 1;
        setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &noSigPipe, sizeof(noSigPipe));

        struct timeval tv;
        tv.tv_sec = 30;
        tv.tv_usec = 0;
        setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

        NSMutableData *hdrBuf = [NSMutableData dataWithCapacity:4096];
        NSData *sep = [@"\r\n\r\n" dataUsingEncoding:NSASCIIStringEncoding];
        NSRange sepRange = NSMakeRange(NSNotFound, 0);

        uint8_t tmp[4096];
        while (hdrBuf.length < 32768) {
            ssize_t n = recv(cfd, tmp, sizeof(tmp), 0);
            if (n <= 0) {
                close(cfd);
                return;
            }
            [hdrBuf appendBytes:tmp length:(NSUInteger)n];
            sepRange = [hdrBuf rangeOfData:sep options:0 range:NSMakeRange(0, hdrBuf.length)];
            if (sepRange.location != NSNotFound)
                break;
        }

        if (sepRange.location == NSNotFound) {
            sendJSONResponse(cfd, 400, @"Bad Request", @{@"ok" : @NO, @"error" : @"Invalid HTTP headers"});
            close(cfd);
            return;
        }

        NSData *headerData = [hdrBuf subdataWithRange:NSMakeRange(0, sepRange.location)];
        NSString *headerStr = [[NSString alloc] initWithData:headerData encoding:NSUTF8StringEncoding];
        NSArray<NSString *> *lines = [headerStr componentsSeparatedByString:@"\r\n"];
        if (lines.count == 0) {
            close(cfd);
            return;
        }

        NSArray<NSString *> *reqParts = [lines[0] componentsSeparatedByString:@" "];
        if (reqParts.count < 2) {
            close(cfd);
            return;
        }

        NSString *method = reqParts[0].uppercaseString;
        NSString *fullTarget = reqParts[1];
        NSString *path = fullTarget;
        NSString *queryStr = @"";
        NSRange qRange = [fullTarget rangeOfString:@"?"];
        if (qRange.location != NSNotFound) {
            path = [fullTarget substringToIndex:qRange.location];
            queryStr = [fullTarget substringFromIndex:qRange.location + 1];
        }
        NSDictionary<NSString *, NSString *> *query = parseQueryString(queryStr);

        NSMutableDictionary<NSString *, NSString *> *headers = [NSMutableDictionary dictionary];
        for (NSUInteger i = 1; i < lines.count; i++) {
            NSRange colon = [lines[i] rangeOfString:@":"];
            if (colon.location != NSNotFound) {
                NSString *k = [[lines[i] substringToIndex:colon.location]
                    stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]].lowercaseString;
                NSString *v = [[lines[i] substringFromIndex:colon.location + 1]
                    stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceCharacterSet]];
                headers[k] = v;
            }
        }

        NSUInteger bodyStart = sepRange.location + sepRange.length;
        const uint8_t *initialBody = (const uint8_t *)hdrBuf.bytes + bodyStart;
        size_t initialBodyLen = (hdrBuf.length > bodyStart) ? (hdrBuf.length - bodyStart) : 0;

        if ([method isEqualToString:@"OPTIONS"]) {
            sendJSONResponse(cfd, 200, @"OK", @{@"ok" : @YES});
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/ping"]) {
            handlePing(cfd);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/rrs"]) {
            handleGetRRS(cfd, query);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/albums"]) {
            handleListAlbums(cfd);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/files"]) {
            handleListFiles(cfd);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/download"]) {
            handleDownloadFile(cfd, query);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/photos"]) {
            handleListPhotos(cfd, query);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/photo_download"]) {
            handleDownloadPhoto(cfd, query);
        } else if ([method isEqualToString:@"GET"] && [path isEqualToString:@"/api/clipboard"]) {
            handleGetClipboard(cfd);
        } else if ([method isEqualToString:@"POST"] && [path isEqualToString:@"/api/clipboard"]) {
            handleSetClipboard(cfd, headers, initialBody, initialBodyLen);
        } else if ([method isEqualToString:@"POST"] && [path isEqualToString:@"/api/upload"]) {
            handleUpload(cfd, query, headers, initialBody, initialBodyLen);
        } else {
            sendJSONResponse(cfd, 404, @"Not Found", @{@"ok" : @NO, @"error" : @"Unknown endpoint"});
        }

        close(cfd);
    }
}

#pragma mark - Lifecycle

void tvStartMediaTransferServer(NSString * _Nullable bindHost, int mediaPort, int vncPort) {
    if (gMediaListenFD != -1)
        return;

    const char *envPort = getenv("TROLLVNC_MEDIA_PORT");
    if (envPort && envPort[0] != '\0') {
        int p = atoi(envPort);
        if (p > 0 && p < 65536)
            mediaPort = p;
    }

    gMediaPort = (mediaPort > 0) ? mediaPort : 5910;
    gMediaVncPort = vncPort;

    int fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        fprintf(stderr, "[MediaTransferServer] socket() failed: %s\n", strerror(errno));
        return;
    }

    int yes = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof(yes));

    int flags = fcntl(fd, F_GETFL, 0);
    if (flags != -1)
        fcntl(fd, F_SETFL, flags | O_NONBLOCK);

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_len = sizeof(addr);
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)gMediaPort);
    addr.sin_addr.s_addr = htonl(INADDR_ANY);

    if (bindHost && bindHost.length > 0) {
        struct in_addr v4;
        if (inet_pton(AF_INET, bindHost.UTF8String, &v4) == 1) {
            addr.sin_addr = v4;
        }
    }

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        fprintf(stderr, "[MediaTransferServer] bind(:%d) failed: %s\n", gMediaPort, strerror(errno));
        close(fd);
        return;
    }

    if (listen(fd, SOMAXCONN) < 0) {
        fprintf(stderr, "[MediaTransferServer] listen() failed: %s\n", strerror(errno));
        close(fd);
        return;
    }

    gMediaListenFD = fd;
    gMediaConnSem = dispatch_semaphore_create(8);
    gMediaQueue = dispatch_queue_create("com.trollvncplus.mediatransfer", DISPATCH_QUEUE_CONCURRENT);
    gMediaAcceptSource = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, (uintptr_t)fd, 0, gMediaQueue);

    dispatch_source_set_event_handler(gMediaAcceptSource, ^{
        while (1) {
            struct sockaddr_storage caddr;
            socklen_t clen = sizeof(caddr);
            int cfd = accept(fd, (struct sockaddr *)&caddr, &clen);
            if (cfd < 0) {
                if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)
                    break;
                break;
            }
            // Prevent GCD thread pool exhaustion under long-running load
            if (dispatch_semaphore_wait(gMediaConnSem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2 * NSEC_PER_SEC))) != 0) {
                close(cfd);
                continue;
            }
            int cflags = fcntl(cfd, F_GETFL, 0);
            if (cflags != -1)
                fcntl(cfd, F_SETFL, cflags & ~O_NONBLOCK);

            dispatch_async(gMediaQueue, ^{
                handleClientConnection(cfd);
                dispatch_semaphore_signal(gMediaConnSem);
            });
        }
    });

    dispatch_source_set_cancel_handler(gMediaAcceptSource, ^{
        if (gMediaListenFD != -1) {
            close(gMediaListenFD);
            gMediaListenFD = -1;
        }
    });

    dispatch_resume(gMediaAcceptSource);
    fprintf(stderr, "[MediaTransferServer] listening on port %d (VNC port %d)\n", gMediaPort, gMediaVncPort);
}

void tvStopMediaTransferServer(void) {
    if (gMediaAcceptSource) {
        dispatch_source_cancel(gMediaAcceptSource);
        gMediaAcceptSource = nil;
    } else if (gMediaListenFD != -1) {
        close(gMediaListenFD);
        gMediaListenFD = -1;
    }
}
