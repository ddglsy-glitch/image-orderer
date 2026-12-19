using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Win32.SafeHandles;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

namespace GlassBox.ImageOrderer
{
    public sealed class OrderWindow : Form
    {
        private readonly Uri entry;
        private readonly string profile;
        private readonly string windowId;
        private readonly string windowRegistrationPath;
        private readonly SafeFileHandle windowRegistration;
        private readonly WebView2 view = new WebView2();
        private readonly JavaScriptSerializer json = new JavaScriptSerializer();
        // Keep the installer check in setup.ps1 in sync with this host requirement.
        // https://learn.microsoft.com/en-us/microsoft-edge/webview2/release-notes/sdk/1-0-1823-32
        private const string MinimumWebViewRuntime = "114.0.1823.32";
        private const string WebViewRuntimeDownload = "https://developer.microsoft.com/en-us/microsoft-edge/webview2/";
        private const int CloseReplyTimeout = 10000;
        private const int CloseSaveTimeout = 20000;
        private enum ClosePhase { Acknowledgement, Save, Choice }
        private readonly Timer closeWatchdog = new Timer();
        private readonly HashSet<CoreWebView2DownloadOperation> zipDownloads =
            new HashSet<CoreWebView2DownloadOperation>();
        private sealed class ZipRequest
        {
            public readonly DateTime ExpiresAt = DateTime.UtcNow.AddMinutes(5);
            public bool BrowserRequested;
        }
        private readonly Dictionary<string, ZipRequest> requestedZipDownloads = new Dictionary<string, ZipRequest>();
        private CoreWebView2 mainCore;
        private string closeRequest;
        private ClosePhase closePhase;
        private bool closePromptOpen;
        private bool closePageUnavailable;
        private bool closeApproved;

        public OrderWindow(Uri entryPoint, string profileDirectory, string windowsDirectory = null,
                           string reservedWindowId = null, IntPtr inheritedRegistration = default(IntPtr))
        {
            if (entryPoint.Scheme != "http" || entryPoint.Host != "127.0.0.1" ||
                entryPoint.UserInfo.Length != 0 || entryPoint.AbsolutePath != "/")
                throw new ArgumentException("启动地址必须是本机图序首页");
            entry = entryPoint;
            profile = Path.GetFullPath(profileDirectory);
            Text = "图序 3.6.0 · 独立版";
            Size = new Size(1380, 880);
            MinimumSize = new Size(780, 480);
            StartPosition = FormStartPosition.CenterScreen;
            WindowState = FormWindowState.Maximized;
            view.Dock = DockStyle.Fill;
            Controls.Add(view);
            Shown += Initialize;
            FormClosing += CheckWindowClose;
            FormClosed += (sender, args) => {
                closeWatchdog.Dispose();
                if (windowRegistration != null)
                {
                    windowRegistration.Dispose();
                    DeleteFileW(windowRegistrationPath);
                }
            };
            closeWatchdog.Tick += (sender, args) => {
                if (closeWatchdog.Enabled)
                    CloseCheckUnavailable();
            };
            if (windowsDirectory != null)
            {
                var directory = WindowsDevicePath(windowsDirectory);
                Guid reserved;
                if (reservedWindowId != null)
                {
                    if (inheritedRegistration == IntPtr.Zero || inheritedRegistration == new IntPtr(-1) ||
                        !Guid.TryParseExact(reservedWindowId, "N", out reserved))
                        throw new ArgumentException("图序窗口启动登记无效。");
                    windowId = reserved.ToString("N");
                    windowRegistration = new SafeFileHandle(inheritedRegistration, true);
                    if (!SetHandleInformation(windowRegistration, 1, 0)) // HANDLE_FLAG_INHERIT
                    {
                        int error = Marshal.GetLastWin32Error();
                        windowRegistration.Dispose();
                        throw new Win32Exception(error, "无法接管图序窗口登记。");
                    }
                }
                else
                {
                    EnsureRegistrationDirectory(directory);
                    windowId = Guid.NewGuid().ToString("N");
                }
                windowRegistrationPath = directory + @"\" + windowId + ".lock";
                if (windowRegistration == null)
                {
                    const uint GenericWrite = 0x40000000, CreateNew = 1, NormalFile = 0x80;
                    windowRegistration = CreateFileW(windowRegistrationPath, GenericWrite, 0, IntPtr.Zero, CreateNew, NormalFile, IntPtr.Zero);
                    if (windowRegistration.IsInvalid)
                        throw new Win32Exception(Marshal.GetLastWin32Error(), "无法登记图序窗口。");
                }
            }
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
        private static extern SafeFileHandle CreateFileW(string path, uint access, uint share, IntPtr security,
                                                        uint disposition, uint flags, IntPtr template);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
        private static extern bool CreateDirectoryW(string path, IntPtr security);

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
        private static extern bool DeleteFileW(string path);

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern bool SetHandleInformation(SafeFileHandle handle, uint mask, uint flags);

        private static string WindowsDevicePath(string path)
        {
            path = path.Replace('/', '\\').TrimEnd('\\');
            if (path.StartsWith(@"\\?\", StringComparison.Ordinal)) return path;
            if (path.StartsWith(@"\\", StringComparison.Ordinal)) return @"\\?\UNC\" + path.Substring(2);
            return @"\\?\" + path;
        }

        [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
        private static extern uint GetDriveTypeW(string root);

        private static bool IsLocalDropPath(string path)
        {
            string name = path.Replace('/', '\\');
            bool extended = name.StartsWith(@"\\?\", StringComparison.Ordinal);
            if (extended) name = name.Substring(4);
            string root;
            if (name.Length >= 3 && ((name[0] >= 'A' && name[0] <= 'Z') || (name[0] >= 'a' && name[0] <= 'z'))
                && name[1] == ':' && name[2] == '\\')
                root = name.Substring(0, 3);
            else {
                int slash = name.IndexOf('\\');
                Guid volume;
                if (!extended || slash <= 6 || !name.StartsWith("Volume", StringComparison.OrdinalIgnoreCase)
                    || !Guid.TryParseExact(name.Substring(6, slash - 6), "B", out volume)) return false;
                root = @"\\?\" + name.Substring(0, slash + 1);
            }
            uint type = GetDriveTypeW(root);
            return type == 2 || type == 3 || type == 5 || type == 6;
        }

        private static void EnsureRegistrationDirectory(string directory)
        {
            if (CreateDirectoryW(directory, IntPtr.Zero))
                return;
            int error = Marshal.GetLastWin32Error();
            int separator = directory.LastIndexOf('\\');
            if (error == 3 && separator > 6) // ERROR_PATH_NOT_FOUND
            {
                EnsureRegistrationDirectory(directory.Substring(0, separator));
                if (CreateDirectoryW(directory, IntPtr.Zero)) return;
                error = Marshal.GetLastWin32Error();
            }
            if (error != 183) // ERROR_ALREADY_EXISTS
                throw new Win32Exception(error, "无法建立图序窗口登记目录。");
        }

        private bool IsLocal(string url)
        {
            Uri candidate;
            return Uri.TryCreate(url, UriKind.Absolute, out candidate) &&
                candidate.Scheme == entry.Scheme && candidate.Host == entry.Host &&
                candidate.Port == entry.Port && candidate.UserInfo.Length == 0;
        }

        private bool IsHome(string url)
        {
            return IsLocal(url) && new Uri(url).AbsolutePath == "/";
        }

        private void CheckWindowClose(object sender, FormClosingEventArgs args)
        {
            if (closeApproved || (args.CloseReason != CloseReason.UserClosing && args.CloseReason != CloseReason.None))
                return;
            if (closeRequest != null || closePromptOpen)
            {
                args.Cancel = true;
                return;
            }
            if (closePageUnavailable)
            {
                args.Cancel = true;
                QueueWindowClose(null, true);
                return;
            }
            var core = mainCore;
            if (core == null || !IsHome(core.Source))
            {
                if (HasOutstandingZipDownload())
                {
                    args.Cancel = true;
                    QueueWindowClose(null, false);
                }
                return;
            }
            args.Cancel = true;

            closeRequest = Guid.NewGuid().ToString("N");
            try
            {
                closePhase = ClosePhase.Acknowledgement;
                PostCloseMessage(core, "glassbox-close-request", closeRequest);
                closeWatchdog.Interval = CloseReplyTimeout;
                closeWatchdog.Start();
            }
            catch (Exception)
            {
                CloseCheckUnavailable();
            }
        }

        private void PostCloseMessage(CoreWebView2 core, string kind, string request)
        {
            core.PostWebMessageAsJson(json.Serialize(new { kind, request_id = request }));
        }

        private void CloseDocumentChanged(bool unavailable)
        {
            closePageUnavailable = unavailable;
            if (closeRequest != null)
                CloseCheckUnavailable();
        }

        private void CloseCheckUnavailable()
        {
            closeWatchdog.Stop();
            var request = closeRequest;
            closeRequest = null;
            CancelPageClose(request);
            QueueWindowClose(null, true);
        }

        private void CancelPageClose(string request)
        {
            try
            {
                var core = mainCore;
                if (request != null && core != null && IsHome(core.Source))
                    PostCloseMessage(core, "glassbox-close-canceled", request);
            }
            catch (Exception) { }
        }

        private void QueueWindowClose(string request, bool saveUnconfirmed)
        {
            closePromptOpen = true;
            BeginInvoke(new Action(() => {
                try
                {
                    var warning = new List<string>();
                    if (saveUnconfirmed)
                        warning.Add("页面暂时没有响应。关闭窗口可能丢失尚未保存的排图。");
                    if (HasOutstandingZipDownload())
                        warning.Add("本窗口有 ZIP 正在下载、暂停或等待校验。关闭窗口可能中断下载。");
                    if (warning.Count > 0 && MessageBox.Show(this, String.Join("\n", warning) + "\n\n仍要关闭窗口吗？",
                            "图序窗口", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                            MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                    {
                        CancelPageClose(request);
                        return;
                    }
                    closeApproved = true;
                    Close();
                }
                finally { closePromptOpen = false; }
            }));
        }

        private void ReceiveCloseReply(object kind, Dictionary<string, object> message)
        {
            object request;
            if (closeRequest == null || !message.TryGetValue("request_id", out request) ||
                !Object.Equals(request, closeRequest))
                return;
            if (Object.Equals(kind, "glassbox-close-started"))
            {
                if (closePhase == ClosePhase.Acknowledgement || closePhase == ClosePhase.Choice)
                {
                    closePhase = ClosePhase.Save;
                    closeWatchdog.Stop();
                    closeWatchdog.Interval = CloseSaveTimeout;
                    closeWatchdog.Start();
                }
                return;
            }
            if (Object.Equals(kind, "glassbox-close-choice"))
            {
                if (closePhase == ClosePhase.Save)
                {
                    closePhase = ClosePhase.Choice;
                    closeWatchdog.Stop();
                }
                return;
            }

            closeWatchdog.Stop();
            var pageRequest = closeRequest;
            closeRequest = null;
            object approved;
            if (message.TryGetValue("approved", out approved) && Object.Equals(approved, true))
                QueueWindowClose(pageRequest, false);
        }

        private void TrackZipDownload(object sender, CoreWebView2DownloadStartingEventArgs args)
        {
            var download = args.DownloadOperation;
            var uri = LocalZipUri(download.Uri);
            if (uri == null) return;
            zipDownloads.Add(download);
            string id = ZipRequestId(uri);
            if (id != null) requestedZipDownloads.Remove(id);
            EventHandler<object> update = null;
            update = (operation, eventArgs) => {
                if (CanContinueZipDownload(download))
                    return;
                download.StateChanged -= update;
                zipDownloads.Remove(download);
            };
            download.StateChanged += update;
            update(download, null);
        }

        private static bool CanContinueZipDownload(CoreWebView2DownloadOperation download)
        {
            return download.State == CoreWebView2DownloadState.InProgress ||
                (download.State == CoreWebView2DownloadState.Interrupted && download.CanResume);
        }

        private Uri LocalZipUri(string address)
        {
            if (!IsLocal(address)) return null;
            var uri = new Uri(address);
            return uri.AbsolutePath.StartsWith("/api/download/", StringComparison.Ordinal) ? uri : null;
        }

        private static string ZipRequestId(Uri uri)
        {
            if (uri == null) return null;
            foreach (var parameter in uri.Query.TrimStart('?').Split('&'))
            {
                Guid id;
                if (parameter.StartsWith("request=", StringComparison.Ordinal) &&
                    Guid.TryParseExact(parameter.Substring("request=".Length), "N", out id))
                    return id.ToString("N");
            }
            return null;
        }

        private void ForgetExpiredZipRequests()
        {
            var now = DateTime.UtcNow;
            var expired = new List<string>();
            foreach (var entry in requestedZipDownloads)
                if (entry.Value.ExpiresAt <= now)
                    expired.Add(entry.Key);
            foreach (var id in expired) requestedZipDownloads.Remove(id);
        }

        private void RememberZipRequest(string id, bool browserRequested)
        {
            ForgetExpiredZipRequests();
            ZipRequest request;
            if (!requestedZipDownloads.TryGetValue(id, out request))
            {
                request = new ZipRequest();
                requestedZipDownloads.Add(id, request);
            }
            request.BrowserRequested |= browserRequested;
        }

        private bool HasOutstandingZipDownload()
        {
            ForgetExpiredZipRequests();
            if (requestedZipDownloads.Count > 0 || (closePageUnavailable && zipDownloads.Count > 0))
                return true;
            foreach (var download in zipDownloads)
                if (CanContinueZipDownload(download))
                    return true;
            return false;
        }

        private async void Initialize(object sender, EventArgs args)
        {
            try
            {
                var options = new CoreWebView2EnvironmentOptions("--disable-background-networking");
                var environment = await CoreWebView2Environment.CreateAsync(null, profile, options);
                string runtimeVersion = environment.BrowserVersionString;
                if (CoreWebView2Environment.CompareBrowserVersions(runtimeVersion, MinimumWebViewRuntime) < 0)
                    throw new NotSupportedException("Microsoft Edge WebView2 Evergreen Runtime 版本过低（当前 " + runtimeVersion +
                        "）。请更新至 " + MinimumWebViewRuntime + " 或更高版本后重启图序。\n" + WebViewRuntimeDownload);
                await view.EnsureCoreWebView2Async(environment);
                var core = view.CoreWebView2;
                mainCore = core;
                core.Settings.AreDevToolsEnabled = false;
                core.Settings.AreHostObjectsAllowed = false;
                core.Settings.AreDefaultContextMenusEnabled = false;
                core.Settings.IsWebMessageEnabled = true;
                core.Settings.IsPasswordAutosaveEnabled = false;
                core.Settings.IsGeneralAutofillEnabled = false;
                core.DownloadStarting += TrackZipDownload;
                core.NavigationStarting += (s, e) => {
                    if (!IsLocal(e.Uri) && !e.Uri.StartsWith("blob:" + entry.GetLeftPart(UriPartial.Authority) + "/", StringComparison.Ordinal))
                        e.Cancel = true;
                };
                // ContentLoading identifies a new document, including reload, without canceling a choice on a fragment change.
                core.ContentLoading += (s, e) => CloseDocumentChanged(e.IsErrorPage);
                core.ProcessFailed += (s, e) => {
                    if (e.ProcessFailedKind == CoreWebView2ProcessFailedKind.RenderProcessExited ||
                        e.ProcessFailedKind == CoreWebView2ProcessFailedKind.BrowserProcessExited)
                        CloseDocumentChanged(true);
                };
                core.FrameNavigationStarting += (s, e) => e.Cancel = true;
                core.NewWindowRequested += (s, e) => e.Handled = true;
                core.PermissionRequested += (s, e) => e.State = CoreWebView2PermissionState.Deny;
                core.LaunchingExternalUriScheme += (s, e) => e.Cancel = true;
                core.AddWebResourceRequestedFilter("*", CoreWebView2WebResourceContext.All);
                core.WebResourceRequested += (s, e) => {
                    if ((e.Request.Uri.StartsWith("http:", StringComparison.OrdinalIgnoreCase) ||
                         e.Request.Uri.StartsWith("https:", StringComparison.OrdinalIgnoreCase)) && !IsLocal(e.Request.Uri))
                        e.Response = environment.CreateWebResourceResponse(null, 403, "Blocked", "");
                    string id = ZipRequestId(LocalZipUri(e.Request.Uri));
                    if (id != null) RememberZipRequest(id, true);
                };
                core.WebResourceResponseReceived += (s, e) => {
                    string id = ZipRequestId(LocalZipUri(e.Request.Uri));
                    if (id != null && e.Response != null &&
                        (e.Response.StatusCode >= 400 || e.Response.StatusCode == 204 || e.Response.StatusCode == 205))
                        requestedZipDownloads.Remove(id);
                };
                AttachDropBridge(core);
                if (windowId != null)
                    await core.AddScriptToExecuteOnDocumentCreatedAsync("window.GLASSBOX_WINDOW_ID = " + json.Serialize(windowId) + ";");
                core.Navigate(entry.AbsoluteUri);
            }
            catch (Exception ex)
            {
                string detail = ex is WebView2RuntimeNotFoundException
                    ? "未检测到 Microsoft Edge WebView2 Evergreen Runtime。请安装 " + MinimumWebViewRuntime +
                      " 或更高版本后重启图序。\n" + WebViewRuntimeDownload
                    : ex.Message;
                MessageBox.Show(this, detail, "图序窗口启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                closeApproved = true;
                Close();
            }
        }

        public void AttachDropBridge(CoreWebView2 core)
        {
            core.WebMessageReceived += (sender, args) => HandleDropMessage(core, args);
        }

        private void HandleDropMessage(CoreWebView2 core, CoreWebView2WebMessageReceivedEventArgs args)
        {
            if (!IsHome(args.Source) || !IsHome(core.Source))
                return;
            bool liquidationDrop = false;
            string liquidationRequestId = null;
            try
            {
                var message = json.DeserializeObject(args.WebMessageAsJson) as Dictionary<string, object>;
                object kind;
                if (message == null || !message.TryGetValue("kind", out kind))
                    return;
                if (Object.Equals(kind, "glassbox-zip-requested") || Object.Equals(kind, "glassbox-zip-failed") ||
                    Object.Equals(kind, "glassbox-zip-status-unavailable"))
                {
                    object value;
                    Guid id;
                    if (ReferenceEquals(core, mainCore) && message.TryGetValue("request_id", out value) &&
                        Guid.TryParseExact(value as string, "N", out id))
                    {
                        string requestId = id.ToString("N");
                        ZipRequest request;
                        if (Object.Equals(kind, "glassbox-zip-requested")) RememberZipRequest(requestId, false);
                        else if (Object.Equals(kind, "glassbox-zip-failed") ||
                                 (requestedZipDownloads.TryGetValue(requestId, out request) && !request.BrowserRequested))
                            requestedZipDownloads.Remove(requestId);
                    }
                    return;
                }
                if (Object.Equals(kind, "glassbox-exit-requested"))
                {
                    if (ReferenceEquals(core, mainCore) && closeRequest == null && !closePromptOpen)
                        BeginInvoke(new Action(Close));
                    return;
                }
                if (Object.Equals(kind, "glassbox-close-started") || Object.Equals(kind, "glassbox-close-choice") ||
                    Object.Equals(kind, "glassbox-close-result"))
                {
                    if (ReferenceEquals(core, mainCore))
                        ReceiveCloseReply(kind, message);
                    return;
                }
                liquidationDrop = Object.Equals(kind, "glassbox-liquidation-drop");
                if (!liquidationDrop && !Object.Equals(kind, "glassbox-drop"))
                    return;
                if (liquidationDrop)
                {
                    object value;
                    Guid id;
                    if (!message.TryGetValue("request_id", out value) || !Guid.TryParseExact(value as string, "N", out id))
                        return;
                    liquidationRequestId = id.ToString("N");
                }
                var paths = new List<string>();
                foreach (var item in args.AdditionalObjects)
                {
                    var file = item as CoreWebView2File;
                    if (file == null || String.IsNullOrWhiteSpace(file.Path) || !Path.IsPathRooted(file.Path))
                        throw new IOException("请从 Windows 资源管理器拖入实际的本地文件夹或图片");
                    if (!IsLocalDropPath(file.Path))
                        throw new IOException("拖入的项目不是可读取的本机文件或目录");
                    paths.Add(file.Path); // The backend checks links and existence before scanning.
                }
                if (paths.Count == 0)
                    throw new IOException("没有接收到可读取的本地路径，请重新拖入或选择目录");
                if (liquidationDrop && paths.Count != 1)
                    throw new IOException("请选择一张图片作为清算图包模板");
                core.PostWebMessageAsJson(json.Serialize(new {
                    kind = liquidationDrop ? "glassbox-liquidation-paths" : "glassbox-paths",
                    paths = paths, request_id = liquidationRequestId
                }));
            }
            catch (Exception ex)
            {
                core.PostWebMessageAsJson(json.Serialize(new {
                    kind = liquidationDrop ? "glassbox-liquidation-drop-error" : "glassbox-drop-error",
                    error = ex.Message, request_id = liquidationRequestId
                }));
            }
        }
    }

    internal static class Program
    {
        [System.Runtime.InteropServices.DllImport("user32.dll")]
        private static extern bool SetProcessDpiAwarenessContext(IntPtr context);

        [STAThread]
        private static int Main(string[] args)
        {
            try
            {
                if (args.Length != 2 && args.Length != 3 && args.Length != 5)
                    throw new ArgumentException("请通过“启动图序”打开专用窗口");
                SetProcessDpiAwarenessContext(new IntPtr(-4));
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                var inherited = args.Length == 5 ? new IntPtr(Int64.Parse(args[4])) : IntPtr.Zero;
                using (var form = new OrderWindow(new Uri(args[0]), args[1], args.Length >= 3 ? args[2] : null,
                                                  args.Length == 5 ? args[3] : null, inherited))
                    Application.Run(form);
                return 0;
            }
            catch (Exception ex)
            {
                MessageBox.Show(ex.Message, "图序启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 2;
            }
        }
    }
}
