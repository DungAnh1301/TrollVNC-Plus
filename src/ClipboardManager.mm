/*
 This file is part of TrollVNC
 Copyright (c) 2025 82Flex <82flex@gmail.com> and contributors

 This program is free software; you can redistribute it and/or modify
 it under the terms of the GNU General Public License version 2
 as published by the Free Software Foundation.

 This program is distributed in the hope that it will be useful,
 but WITHOUT ANY WARRANTY; without even the implied warranty of
 MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
 GNU General Public License for more details.

 You should have received a copy of the GNU General Public License
 along with this program. If not, see <https://www.gnu.org/licenses/>.
*/

#if !__has_feature(objc_arc)
#warning This file must be compiled with ARC. Use -fobjc-arc flag.
#endif

#import <UIKit/UIKit.h>
#import <dlfcn.h>
#import <notify.h>
#import <objc/message.h>
#import <signal.h>
#import <sys/stat.h>
#import <sys/sysctl.h>

#import "ClipboardManager.h"
#import "Logging.h"

static NSString *const kPasteboardDarwinNotification = @"com.apple.pasteboard.notify.changed";

static inline UIPasteboard *tvResolveGeneralPasteboard(BOOL createIfNeeded) {
    if (createIfNeeded) {
        UIPasteboard *pb = [UIPasteboard pasteboardWithName:UIPasteboardNameGeneral create:YES];
        if (pb)
            return pb;
    }
    return [UIPasteboard generalPasteboard];
}

@interface ClipboardManager ()
@property(nonatomic, assign) int notifyToken;
@property(nonatomic, assign, getter=isStarted) BOOL started;
@property(nonatomic, copy) NSString *_Nullable lastSetValue;
@property(nonatomic, assign) NSInteger lastObservedChangeCount;   // last seen changeCount from UIPasteboard
@property(nonatomic, assign) NSInteger lastLocalSetBaselineCount; // changeCount observed right before a local set
@property(nonatomic, assign) NSInteger suppressNextCallbacks;     // >0: skip next onChange and one system notify once
@property(nonatomic, copy) NSString *_Nullable lastSpoofedBundleID;
@property(nonatomic, assign) NSInteger lastSpoofedChangeCount;
@property(nonatomic, assign) BOOL remoteContentPendingSpoof;
@property(atomic, copy, readwrite) NSString *lastSpoofStatus;
@end

#if !TARGET_IPHONE_SIMULATOR
static void tvEnsureLayoutMonitorStarted(void);
#endif

@implementation ClipboardManager

+ (instancetype)sharedManager {
    static ClipboardManager *_inst = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        _inst = [[self alloc] init];
    });
    return _inst;
}

- (instancetype)init {
    if (self = [super init]) {
        _notifyToken = 0;
        _started = NO;
        _lastObservedChangeCount = -1;
        _lastLocalSetBaselineCount = -1;
        _suppressNextCallbacks = 0;
        _lastSpoofedBundleID = nil;
        _lastSpoofedChangeCount = -1;
        _remoteContentPendingSpoof = NO;
        _lastSpoofStatus = @"init";
    }
    return self;
}

- (void)dealloc {
    [self stop];
}

- (void)start {
    if (self.started) {
        TVLog("start called but already started");
        return;
    }

    self.started = YES;
    TVLog("Starting clipboard monitoring");

    // Register Darwin notification for pasteboard changes
    __weak __typeof(self) weakSelf = self;
    int token = 0;
    uint32_t status =
        notify_register_dispatch(kPasteboardDarwinNotification.UTF8String, &token, dispatch_get_main_queue(), ^(int t) {
            __strong __typeof(weakSelf) selfRef = weakSelf;
            if (!selfRef)
                return;
            [selfRef handlePasteboardChangeFromSystem];
        });

    if (status == NOTIFY_STATUS_OK) {
        self.notifyToken = token;
        TVLog("Registered for pasteboard notifications (token=%d)", token);
    } else {
        self.notifyToken = 0;
        TVLog("Failed to register pasteboard notifications (status=%u)", status);
    }

    // Initialize baseline change count to avoid spurious first-time callbacks
    dispatch_async(dispatch_get_main_queue(), ^{
#if !TARGET_IPHONE_SIMULATOR
        if (@available(iOS 16.0, *)) {
            tvEnsureLayoutMonitorStarted();
        }
#endif
        UIPasteboard *pb = [UIPasteboard generalPasteboard];
        self.lastObservedChangeCount = pb.changeCount;
        TVLog("Initial pasteboard changeCount=%ld", (long)self.lastObservedChangeCount);
    });
}

- (void)stop {
    if (!self.started) {
        TVLog("stop called but not started");
        return;
    }

    self.started = NO;
    TVLog("Stopping clipboard monitoring");

    if (self.notifyToken != 0) {
        notify_cancel(self.notifyToken);
        TVLog("Notification token %d canceled", self.notifyToken);
        self.notifyToken = 0;
    }
}

- (nullable NSString *)currentString {
    UIPasteboard *pb = [UIPasteboard generalPasteboard];
    NSString *text = pb.string;
    if (text.length == 0)
        return nil;
    return text;
}

- (void)setString:(NSString *)text {
    if (!text)
        return;

    UIPasteboard *pb = [UIPasteboard generalPasteboard];

    // Record the baseline count before our local set; the system will bump it later in the loop.
    self.lastLocalSetBaselineCount = pb.changeCount;
    self.lastSetValue = [text copy];
    TVLog("Local setString length=%lu, baseline=%ld", (unsigned long)text.length, (long)self.lastLocalSetBaselineCount);
    pb.string = text;

    // Proactively trigger a callback so upstream can sync to remote immediately
    TVLog("Proactively dispatching local change to onChange callback");
    [self dispatchChangeIfNeededFromLocal:YES];
}

- (void)setStringFromRemote:(NSString *)text {
    if (!text)
        return;

    // Use create:YES so com.apple.UIKit.pboard.general is recreated even right after a Pasteboard cache wipe
    UIPasteboard *pb = tvResolveGeneralPasteboard(YES);

    // Baseline before set; suppress the single resulting system Darwin notification to avoid echo
    NSInteger baseline = pb.changeCount;
    self.lastLocalSetBaselineCount = baseline;
    self.lastSetValue = [text copy];
    self.suppressNextCallbacks = 1;
    TVLog("Remote setString length=%lu, baseline=%ld, suppression=%ld", (unsigned long)text.length,
          (long)self.lastLocalSetBaselineCount, (long)self.suppressNextCallbacks);

    [pb setString:text];
    if (pb.changeCount == baseline) {
        // Fallback explicit UTF-8 item dictionary in case background daemon setString: no-oped on fresh pasted session
        pb = tvResolveGeneralPasteboard(YES);
        [pb setItems:@[ @{@"public.utf8-plain-text" : text} ] options:@{}];
    }
    self.lastSpoofedBundleID = nil;
    self.lastSpoofedChangeCount = -1;
    self.remoteContentPendingSpoof = YES;
    // Proactively align originator metadata to the currently focused app on iOS 16+ so Ctrl+V is 0ms later
    [self spoofOriginatorToFrontmostAppIfNeeded:NO];
    // Do NOT proactively callback: remote already has the content
}

#if !TARGET_IPHONE_SIMULATOR
static NSString *gFBSFrontmostBundleID = nil;
static id gFBSLayoutMonitor = nil;

static NSString *_Nullable tvExtractFrontmostFromLayout(id layout) {
    if (!layout || ![layout respondsToSelector:@selector(elements)])
        return nil;
    NSArray *elements = ((NSArray *(*)(id, SEL))objc_msgSend)(layout, @selector(elements));
    NSString *fallback = nil;
    for (id el in [elements reverseObjectEnumerator]) {
        BOOL isApp = [el respondsToSelector:@selector(isUIApplicationElement)]
                         ? ((BOOL (*)(id, SEL))objc_msgSend)(el, @selector(isUIApplicationElement))
                         : NO;
        if (!isApp)
            continue;
        NSString *bid = [el respondsToSelector:@selector(bundleIdentifier)]
                            ? ((NSString *(*)(id, SEL))objc_msgSend)(el, @selector(bundleIdentifier))
                            : nil;
        if (bid.length == 0 || [bid isEqualToString:@"com.apple.springboard"])
            continue;
        NSInteger role = [el respondsToSelector:@selector(layoutRole)]
                             ? ((NSInteger (*)(id, SEL))objc_msgSend)(el, @selector(layoutRole))
                             : 0;
        if (role == 1)
            return bid;
        if (!fallback)
            fallback = bid;
    }
    return fallback;
}

static void tvEnsureLayoutMonitorStarted(void) {
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        Class monCls = NSClassFromString(@"FBSDisplayLayoutMonitor");
        Class cfgCls = NSClassFromString(@"FBSDisplayLayoutMonitorConfiguration");
        if (monCls && cfgCls &&
            [cfgCls respondsToSelector:@selector(configurationForDefaultMainDisplayMonitor)] &&
            [monCls respondsToSelector:@selector(monitorWithConfiguration:)]) {
            id cfg = ((id (*)(id, SEL))objc_msgSend)(cfgCls, @selector(configurationForDefaultMainDisplayMonitor));
            if (cfg && [cfg respondsToSelector:@selector(setTransitionHandler:)]) {
                void (^handler)(id, id, id) = ^(id monitor, id layout, id ctx) {
                    (void)monitor;
                    (void)ctx;
                    NSString *bid = tvExtractFrontmostFromLayout(layout);
                    if (bid.length > 0) {
                        @synchronized(monCls) {
                            gFBSFrontmostBundleID = [bid copy];
                        }
                    }
                };
                ((void (*)(id, SEL, id))objc_msgSend)(cfg, @selector(setTransitionHandler:), handler);
            }
            gFBSLayoutMonitor = ((id (*)(id, SEL, id))objc_msgSend)(monCls, @selector(monitorWithConfiguration:), cfg);
            if (gFBSLayoutMonitor && [gFBSLayoutMonitor respondsToSelector:@selector(currentLayout)]) {
                id curLayout = ((id (*)(id, SEL))objc_msgSend)(gFBSLayoutMonitor, @selector(currentLayout));
                NSString *bid = tvExtractFrontmostFromLayout(curLayout);
                if (bid.length > 0) {
                    @synchronized(monCls) {
                        gFBSFrontmostBundleID = [bid copy];
                    }
                }
            }
        }
    });
}

static NSString *_Nullable tvCopyFrontmostBundleID(void) {
    // 1. Primary: FrontBoardServices FBSDisplayLayoutMonitor (works reliably on iOS 14-18)
    tvEnsureLayoutMonitorStarted();
    if (gFBSLayoutMonitor && [gFBSLayoutMonitor respondsToSelector:@selector(currentLayout)]) {
        id curLayout = ((id (*)(id, SEL))objc_msgSend)(gFBSLayoutMonitor, @selector(currentLayout));
        NSString *liveBid = tvExtractFrontmostFromLayout(curLayout);
        if (liveBid.length > 0) {
            return liveBid;
        }
    }
    Class monCls = NSClassFromString(@"FBSDisplayLayoutMonitor");
    if (monCls) {
        @synchronized(monCls) {
            if (gFBSFrontmostBundleID.length > 0) {
                return gFBSFrontmostBundleID;
            }
        }
    }

    // 2. Fallback: SpringBoardServices SBSCopyFrontmostApplicationDisplayIdentifier
    static CFStringRef (*fnCopyFrontmost)(void) = NULL;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        void *h = dlopen("/System/Library/PrivateFrameworks/SpringBoardServices.framework/SpringBoardServices", RTLD_LAZY);
        if (h) {
            fnCopyFrontmost = (CFStringRef (*)(void))dlsym(h, "SBSCopyFrontmostApplicationDisplayIdentifier");
        }
    });
    if (!fnCopyFrontmost)
        return nil;
    CFStringRef cfBid = fnCopyFrontmost();
    if (!cfBid)
        return nil;
    return (__bridge_transfer NSString *)cfBid;
}

static void tvRestartPastedDaemon(void) {
    int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0};
    size_t sz = 0;
    if (sysctl(mib, 4, NULL, &sz, NULL, 0) != 0 || sz == 0)
        return;
    struct kinfo_proc *procs = (struct kinfo_proc *)malloc(sz);
    if (!procs)
        return;
    if (sysctl(mib, 4, procs, &sz, NULL, 0) == 0) {
        size_t count = sz / sizeof(struct kinfo_proc);
        for (size_t i = 0; i < count; i++) {
            if (strcmp(procs[i].kp_proc.p_comm, "pasted") == 0) {
                pid_t pid = procs[i].kp_proc.p_pid;
                if (pid > 1) {
                    kill(pid, SIGKILL);
                }
            }
        }
    }
    free(procs);
}

static NSURL *_Nullable tvResolveGeneralManifestURL(Class pbItemCollectionCls, Class pbKeyedUnarchiverCls) {
    static NSURL *(*fnStorageRoot)(void) = NULL;
    static NSString *(*fnSHA1)(NSString *) = NULL;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        void *h = dlopen("/System/Library/PrivateFrameworks/Pasteboard.framework/Pasteboard", RTLD_LAZY);
        if (h) {
            fnStorageRoot = (NSURL *(*)(void))dlsym(h, "PBStorageRootURL");
            fnSHA1 = (NSString *(*)(NSString *))dlsym(h, "PBSHA1HashOfString");
        }
    });
    NSMutableArray<NSURL *> *roots = [NSMutableArray array];
    NSURL *apiRoot = fnStorageRoot ? fnStorageRoot() : nil;
    if (apiRoot)
        [roots addObject:apiRoot];
    NSURL *mobileRoot = [NSURL fileURLWithPath:@"/private/var/mobile/Library/Caches/com.apple.Pasteboard" isDirectory:YES];
    if (!apiRoot || ![apiRoot.path isEqualToString:mobileRoot.path])
        [roots addObject:mobileRoot];

    NSFileManager *fm = [NSFileManager defaultManager];
    if (fnSHA1) {
        NSString *hashDir = fnSHA1(@"com.apple.UIKit.pboard.general");
        if (hashDir.length > 0) {
            for (NSURL *rootURL in roots) {
                NSURL *cand = [[rootURL URLByAppendingPathComponent:hashDir isDirectory:YES]
                    URLByAppendingPathComponent:@"Manifest.plist"
                                    isDirectory:NO];
                if ([fm fileExistsAtPath:cand.path]) {
                    return cand;
                }
            }
        }
    }
    // Fallback: scan subdirectories across candidate roots for the general pasteboard Manifest.plist
    for (NSURL *rootURL in roots) {
      NSArray<NSURL *> *entries = [fm contentsOfDirectoryAtURL:rootURL
                                    includingPropertiesForKeys:@[ NSURLIsDirectoryKey ]
                                                       options:NSDirectoryEnumerationSkipsHiddenFiles
                                                         error:nil];
      for (NSURL *dir in entries) {
        NSURL *cand = [dir URLByAppendingPathComponent:@"Manifest.plist" isDirectory:NO];
        if (![fm fileExistsAtPath:cand.path])
            continue;
        NSData *raw = [NSData dataWithContentsOfURL:cand];
        if (!raw)
            continue;
        id unarchiver = pbKeyedUnarchiverCls
                            ? [[pbKeyedUnarchiverCls alloc] initForReadingFromData:raw error:nil]
                            : [[NSKeyedUnarchiver alloc] initForReadingFromData:raw error:nil];
        if (!unarchiver)
            continue;
        if ([pbItemCollectionCls respondsToSelector:@selector(allowedClassesForSecureCoding)]) {
            NSSet *allowed = ((NSSet *(*)(id, SEL))objc_msgSend)(pbItemCollectionCls,
                                                                 @selector(allowedClassesForSecureCoding));
            if (allowed && [unarchiver respondsToSelector:@selector(setAllowedClasses:)]) {
                ((void (*)(id, SEL, id))objc_msgSend)(unarchiver, @selector(setAllowedClasses:), allowed);
            }
        }
        id col = [unarchiver decodeObjectOfClass:pbItemCollectionCls forKey:NSKeyedArchiveRootObjectKey];
        [unarchiver finishDecoding];
        if (col && [col respondsToSelector:@selector(name)]) {
            NSString *pbName = ((NSString *(*)(id, SEL))objc_msgSend)(col, @selector(name));
            if ([pbName isEqualToString:@"com.apple.UIKit.pboard.general"]) {
                return cand;
            }
        }
      }
    }
    return nil;
}
#endif

- (BOOL)spoofOriginatorToFrontmostAppIfNeeded:(BOOL)forceCheck {
#if TARGET_IPHONE_SIMULATOR
    (void)forceCheck;
    return NO;
#else
    if (@available(iOS 16.0, *)) {
      @synchronized(self) {
        // Only rewrite pasteboard provenance when remote content was placed by fakeRemote
        if (!self.remoteContentPendingSpoof)
            return NO;

        NSString *frontBid = tvCopyFrontmostBundleID();
        if (frontBid.length == 0 || [frontBid isEqualToString:@"com.apple.springboard"]) {
            self.lastSpoofStatus = [NSString stringWithFormat:@"skip:front=%@", frontBid ?: @"nil"];
            return NO;
        }
        // Fast-path: already spoofed to this exact frontmost app
        if (self.lastSpoofedBundleID && [self.lastSpoofedBundleID isEqualToString:frontBid]) {
            self.lastSpoofStatus = [NSString stringWithFormat:@"cached:%@", frontBid];
            return NO;
        }

        // Ensure Pasteboard.framework is loaded
        dlopen("/System/Library/PrivateFrameworks/Pasteboard.framework/Pasteboard", RTLD_LAZY);
        Class pbItemCollectionCls = NSClassFromString(@"PBItemCollection");
        Class pbKeyedUnarchiverCls = NSClassFromString(@"PBKeyedUnarchiver");
        Class lsBundleRecordCls = NSClassFromString(@"LSBundleRecord");
        if (!pbItemCollectionCls || !lsBundleRecordCls) {
            self.lastSpoofStatus = @"err:no_classes";
            return NO;
        }

        NSURL *manifestURL = tvResolveGeneralManifestURL(pbItemCollectionCls, pbKeyedUnarchiverCls);
        if (!manifestURL) {
            self.lastSpoofStatus = @"err:no_manifest";
            return NO;
        }

        // Preserve existing file ownership & permissions (pasted runs as mobile uid=501)
        struct stat st;
        uid_t origUid = 501;
        gid_t origGid = 501;
        mode_t origMode = 0644;
        if (stat(manifestURL.path.fileSystemRepresentation, &st) == 0) {
            origUid = st.st_uid;
            origGid = st.st_gid;
            origMode = st.st_mode & 0777;
        }

        NSData *raw = [NSData dataWithContentsOfURL:manifestURL];
        if (!raw)
            return NO;

        NSError *err = nil;
        NSKeyedUnarchiver *unarchiver =
            pbKeyedUnarchiverCls
                ? (NSKeyedUnarchiver *)[[pbKeyedUnarchiverCls alloc] initForReadingFromData:raw error:&err]
                : [[NSKeyedUnarchiver alloc] initForReadingFromData:raw error:&err];
        if (!unarchiver)
            return NO;

        [unarchiver setDecodingFailurePolicy:NSDecodingFailurePolicySetErrorAndReturn];
        if ([pbItemCollectionCls respondsToSelector:@selector(allowedClassesForSecureCoding)]) {
            NSSet *allowed = ((NSSet *(*)(id, SEL))objc_msgSend)(pbItemCollectionCls,
                                                                 @selector(allowedClassesForSecureCoding));
            if (allowed && [unarchiver respondsToSelector:@selector(setAllowedClasses:)]) {
                ((void (*)(id, SEL, id))objc_msgSend)(unarchiver, @selector(setAllowedClasses:), allowed);
            }
        }
        id col = [unarchiver decodeObjectOfClass:pbItemCollectionCls forKey:NSKeyedArchiveRootObjectKey];
        [unarchiver finishDecoding];
        if (!col) {
            self.lastSpoofStatus = [NSString stringWithFormat:@"err:decode:%@", unarchiver.error.localizedDescription ?: @"nil"];
            return NO;
        }

        // Look up LSBundleRecord for frontmost app to get exact persistentIdentifier, teamID, localizedName
        SEL selRec = @selector(bundleRecordWithBundleIdentifier:allowPlaceholder:error:);
        if (![lsBundleRecordCls respondsToSelector:selRec]) {
            self.lastSpoofStatus = @"err:no_ls_sel";
            return NO;
        }
        NSError *lsErr = nil;
        id rec = ((id (*)(id, SEL, NSString *, BOOL, NSError **))objc_msgSend)(
            lsBundleRecordCls, selRec, frontBid, NO, &lsErr);
        if (!rec) {
            self.lastSpoofStatus = [NSString stringWithFormat:@"err:ls:%@:%@", frontBid, lsErr.localizedDescription ?: @"nil"];
            return NO;
        }

        NSData *persistID = [rec respondsToSelector:@selector(persistentIdentifier)]
                                ? ((NSData *(*)(id, SEL))objc_msgSend)(rec, @selector(persistentIdentifier))
                                : nil;
        NSString *teamID = [rec respondsToSelector:@selector(teamIdentifier)]
                               ? ((NSString *(*)(id, SEL))objc_msgSend)(rec, @selector(teamIdentifier))
                               : nil;
        NSString *locName = [rec respondsToSelector:@selector(localizedName)]
                                ? ((NSString *(*)(id, SEL))objc_msgSend)(rec, @selector(localizedName))
                                : nil;

        // Check if Manifest.plist already has matching provenance
        NSString *curBid = [col respondsToSelector:@selector(originatorBundleID)]
                               ? ((NSString *(*)(id, SEL))objc_msgSend)(col, @selector(originatorBundleID))
                               : nil;
        NSData *curPid = [col respondsToSelector:@selector(originatorPersistentID)]
                             ? ((NSData *(*)(id, SEL))objc_msgSend)(col, @selector(originatorPersistentID))
                             : nil;
        if ([curBid isEqualToString:frontBid] &&
            ((!persistID && !curPid) || (persistID && curPid && [curPid isEqualToData:persistID]))) {
            self.lastSpoofedBundleID = frontBid;
            return NO;
        }

        if (persistID && [col respondsToSelector:@selector(setOriginatorPersistentID:)]) {
            ((void (*)(id, SEL, id))objc_msgSend)(col, @selector(setOriginatorPersistentID:), persistID);
        }
        if ([col respondsToSelector:@selector(setOriginatorBundleID:)]) {
            ((void (*)(id, SEL, id))objc_msgSend)(col, @selector(setOriginatorBundleID:), frontBid);
        }
        if (teamID && [col respondsToSelector:@selector(setOriginatorTeamID:)]) {
            ((void (*)(id, SEL, id))objc_msgSend)(col, @selector(setOriginatorTeamID:), teamID);
        }
        if (locName && [col respondsToSelector:@selector(setOriginatorLocalizedName:)]) {
            ((void (*)(id, SEL, id))objc_msgSend)(col, @selector(setOriginatorLocalizedName:), locName);
        }

        NSError *archErr = nil;
        NSData *updated = [NSKeyedArchiver archivedDataWithRootObject:col requiringSecureCoding:YES error:&archErr];
        if (!updated || archErr) {
            self.lastSpoofStatus = [NSString stringWithFormat:@"err:archive:%@", archErr.localizedDescription ?: @"nil"];
            return NO;
        }

        if (![updated writeToURL:manifestURL atomically:YES]) {
            self.lastSpoofStatus = [NSString stringWithFormat:@"err:write:%@", manifestURL.path];
            return NO;
        }

        chown(manifestURL.path.fileSystemRepresentation, origUid, origGid);
        chmod(manifestURL.path.fileSystemRepresentation, origMode);

        // Restart pasted so it reloads Manifest.plist with the new native originator on next paste
        tvRestartPastedDaemon();
        self.lastSpoofedBundleID = frontBid;
        self.lastSpoofStatus = [NSString stringWithFormat:@"ok:%@", frontBid];
        TVLog("Spoofed pasteboard originator to %@ for native paste", frontBid);
        return YES;
      }
    }
    return NO;
#endif
}

#pragma mark - Internal

- (void)handlePasteboardChangeFromSystem {

    // System change notification received (triggered by external apps or by our own set)
    UIPasteboard *pb = [UIPasteboard generalPasteboard];
    NSInteger currentCount = pb.changeCount;
    TVLog("System pasteboard changed: changeCount=%ld (last=%ld)", (long)currentCount,
          (long)self.lastObservedChangeCount);

    // Ignore duplicate or out-of-order notifications
    if (self.lastObservedChangeCount == currentCount) {
        TVLog("Ignoring duplicate pasteboard notification");
        return;
    }

    // Advance baseline and then process
    self.lastObservedChangeCount = currentCount;
    TVLog("Dispatching change from system notification");
    [self dispatchChangeIfNeededFromLocal:NO];
}

- (void)dispatchChangeIfNeededFromLocal:(BOOL)local {
    NSString *current = [self currentString];

    // If suppression is active, consume one token and skip
    if (self.suppressNextCallbacks > 0) {
        self.suppressNextCallbacks -= 1;
        TVLog("Suppression active (%ld left); skipping callback", (long)self.suppressNextCallbacks);
        return;
    }

    // Avoid loop: If this matches the value we just set and this call is from the system notification, ignore it.
    // If it’s a local setString call, allow the callback so the remote can be updated.
    if (!local && self.lastSetValue &&
        ((current ?: (id)NSNull.null) == (id)NSNull.null ? YES : [self.lastSetValue isEqualToString:current ?: @""])) {
        // Clear the flag once, but do not callback
        self.lastSetValue = nil;
        TVLog("Ignoring echo of locally set value from system notification");
        return;
    }

    // Optional extra guard when called from system: if we just performed a local set and
    // changeCount hasn’t advanced past the baseline, skip. This protects from edge cases
    // where multiple notifications arrive in the same loop.
    if (!local && self.lastLocalSetBaselineCount >= 0) {

        UIPasteboard *pb = [UIPasteboard generalPasteboard];
        if (pb.changeCount <= self.lastLocalSetBaselineCount) {
            TVLog("Skipping due to unchanged changeCount <= baseline (%ld <= %ld)", (long)pb.changeCount,
                  (long)self.lastLocalSetBaselineCount);
            return;
        }

        // Once we’ve seen a changeCount advance, clear the baseline
        self.lastLocalSetBaselineCount = -1;
    }

    // Clear lastSetValue to avoid holding references
    self.lastSetValue = nil;
    if (!local) {
        @synchronized(self) {
            self.remoteContentPendingSpoof = NO;
            self.lastSpoofedBundleID = nil;
        }
    }

    void (^cb)(NSString *_Nullable) = self.onChange;
    if (cb) {
        // Ensure callback is invoked on the main thread
        TVLog("Invoking onChange with %s string (len=%lu)", local ? "local" : "system", (unsigned long)current.length);
        if ([NSThread isMainThread]) {
            cb(current);
        } else {
            dispatch_async(dispatch_get_main_queue(), ^{
                cb(current);
            });
        }
    }
}

@end
