// Run on an unactivated Windows test desktop. Send Shell IDataObject directly
// into WebView2's documented OLE target, or browser input into the shipped control.
using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using GlassBox.ImageOrderer;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using OleData = System.Runtime.InteropServices.ComTypes.IDataObject;

internal static class NativeDropProbe
{
    // Slots defined in the pinned Microsoft WebView2.h. The .NET wrapper exposes
    // DragLeave only, so obtain this documented COM interface on our own controller.
    [ComImport, Guid("9570570e-4d76-4361-9ee1-f04d0dbdfb1e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IOleWebView
    {
        void GetRootVisualTarget(); void SetRootVisualTarget(); void SendMouseInput(); void SendPointerInput();
        void GetCursor(); void GetSystemCursorId(); void AddCursorChanged(); void RemoveCursorChanged();
        void GetAutomationProvider();
        void DragEnter(OleData data, uint key, Point point, ref uint effect);
        void DragLeave();
        void DragOver(uint key, Point point, ref uint effect);
        void Drop(OleData data, uint key, Point point, ref uint effect);
    }

    [DllImport("shell32.dll", CharSet = CharSet.Unicode)] static extern int SHParseDisplayName(string name, IntPtr binding, out IntPtr pidl, uint attrs, IntPtr value);
    [DllImport("shell32.dll")] static extern IntPtr ILFindLastID(IntPtr pidl);
    [DllImport("shell32.dll")] static extern int SHCreateDataObject(IntPtr parent, uint count, IntPtr[] children, IntPtr inner, ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out OleData data);

    private static async Task SendShellSelection(IOleWebView target, string[] paths, Point point)
    {
        string parent = Path.GetDirectoryName(paths[0]);
        if (paths.Any(p => Path.GetDirectoryName(p) != parent)) throw new ArgumentException("Use sibling paths for one Shell selection");
        var pidls = new List<IntPtr>();
        OleData data = null;
        try
        {
            foreach (string item in new [] { parent }.Concat(paths))
            {
                IntPtr id;
                Marshal.ThrowExceptionForHR(SHParseDisplayName(item, IntPtr.Zero, out id, 0, IntPtr.Zero));
                pidls.Add(id);
            }
            var children = pidls.Skip(1).Select(ILFindLastID).ToArray();
            Guid iid = typeof(OleData).GUID;
            Marshal.ThrowExceptionForHR(SHCreateDataObject(pidls[0], (uint)children.Length, children, IntPtr.Zero, ref iid, out data));
            uint effect = 1;
            target.DragEnter(data, 1, point, ref effect);
            for (int i = 0; i < 6; i++)
            {
                await Task.Delay(60);
                effect = 1;
                target.DragOver(1, new Point(point.X+i, point.Y), ref effect);
            }
            effect = 1;
            target.Drop(data, 0, point, ref effect);
        }
        finally
        {
            if (data != null) Marshal.ReleaseComObject(data);
            foreach (var id in pidls) Marshal.FreeCoTaskMem(id);
        }
    }

    private static async Task Wait(CoreWebView2 core, string predicate)
    {
        for (int i = 0; i < 110; i++)
        {
            if (await core.ExecuteScriptAsync(predicate) == "true") return;
            await Task.Delay(100);
        }
        string state = await core.ExecuteScriptAsync(
            "JSON.stringify({events:window.probeEvents,errors:window.probeError,notice:document.getElementById('notice')?.textContent," +
            "dialog:document.querySelector('dialog[open]')?.id,status:typeof S==='object'?{hasSession:!!S.session,dirty:S.dirty,saved:S.saved}:null," +
            "liquidation:document.getElementById('liquidation-dialog')?.open?{input:document.getElementById('liquidation-input')?.value," +
            "error:document.getElementById('liquidation-error')?.textContent,issues:document.getElementById('liquidation-problems')?.textContent," +
            "summary:document.getElementById('liquidation-review-summary')?.textContent}:null})");
        throw new TimeoutException("Page did not reach " + predicate + " " + state);
    }

    private static async Task SendBrowserInput(CoreWebView2 core, string[] files, Point point)
    {
        var json = new JavaScriptSerializer();
        foreach (string phase in new [] {"dragEnter", "dragOver", "drop"})
        {
            string args = json.Serialize(new {type = phase, x = point.X, y = point.Y,
                data = new {items = new object[0], files = files, dragOperationsMask = 1}});
            await core.CallDevToolsProtocolMethodAsync("Input.dispatchDragEvent", args);
            await Task.Delay(100);
        }
    }

    private static async Task<Point> DropPoint(CoreWebView2 core, Dictionary<string,object> scenario)
    {
        if (!scenario.ContainsKey("drop_target")) return new Point(440, 280);
        var json = new JavaScriptSerializer();
        string target = json.Serialize(scenario["drop_target"]);
        string bounds = await core.ExecuteScriptAsync("(() => { const box = document.getElementById(" + target +
            ").getBoundingClientRect(); return [Math.round(box.left + box.width / 2), Math.round(box.top + box.height / 2)]; })()");
        int[] point = json.Deserialize<int[]>(bounds);
        return new Point(point[0], point[1]);
    }

    [STAThread]
    private static int Main(string[] args)
    {
        var log = new StreamWriter(args[4], false, System.Text.Encoding.UTF8) {AutoFlush = true};
        Console.SetOut(log);
        Console.SetError(log);
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        int result = 2;
        var cases = new JavaScriptSerializer().Deserialize<List<Dictionary<string,object>>>(File.ReadAllText(args[2]));
        using (var form = new OrderWindow(new Uri(args[0]), args[1], args.Length > 5 ? args[5] : null))
        {
            form.WindowState = FormWindowState.Normal;
            form.Size = new Size(920, 570);
            form.Shown += async (s, e) => {
                CoreWebView2CompositionController composition = null;
                try
                {
                    var view = (WebView2)form.Controls[0];
                    for (int n = 0; view.CoreWebView2 == null && n < 130; n++) await Task.Delay(100);
                    var core = view.CoreWebView2;
                    if (core == null) throw new TimeoutException("The private WebView did not start");
                    if (args[3] == "exit")
                    {
                        await Wait(core, "typeof mayReceiveDrop==='function' && mayReceiveDrop() && !!window.GLASSBOX_WINDOW_ID");
                        var started = DateTime.UtcNow;
                        form.FormClosed += (sender, evt) => {
                            if ((DateTime.UtcNow - started).TotalMilliseconds >= 300)
                            {
                                Console.WriteLine("WEBVIEW_EXIT_BUTTON PASS");
                                result = 0;
                            }
                        };
                        await core.ExecuteScriptAsync("busy(true);setTimeout(()=>busy(false),400);$('exit-button').click()");
                        return;
                    }
                    IOleWebView target = null;
                    if (args[3] == "ole")
                    {
                        composition = await core.Environment.CreateCoreWebView2CompositionControllerAsync(form.Handle);
                        // Keep the synthetic content viewport independent of the
                        // Windows desktop scale and the host window's nonclient area.
                        composition.ShouldDetectMonitorScaleChanges = false;
                        composition.RasterizationScale = 1.0;
                        composition.ZoomFactor = 1.0;
                        composition.Bounds = new Rectangle(0, 0, 1280, 680);
                        composition.IsVisible = composition.AllowExternalDrop = true;
                        var raw = typeof(CoreWebView2CompositionController).GetProperty("_nativeICoreWebView2CompositionController3", BindingFlags.NonPublic | BindingFlags.Instance);
                        target = (IOleWebView)raw.GetValue(composition, null);
                        core = composition.CoreWebView2;
                        form.AttachDropBridge(core);
                        core.Navigate(args[0]);
                    }
                    foreach (var c in cases)
                    {
                        await Wait(core, (string)c["before"]);
                        if (composition != null && c.ContainsKey("viewport"))
                        {
                            var size = ((System.Collections.IEnumerable)c["viewport"]).Cast<int>().ToArray();
                            composition.Bounds = new Rectangle(0, 0, size[0], size[1]);
                            await Wait(core, "innerWidth===" + size[0] + " && innerHeight===" + size[1]);
                        }
                        await core.ExecuteScriptAsync("window.probeEvents=[];if(!window.probeListening){window.probeListening=true;for(const type of ['dragenter','dragover','drop'])window.addEventListener(type,e=>{if(probeEvents.length<30)probeEvents.push([type,e.target.tagName])},{capture:true});chrome.webview.addEventListener('message',e=>probeEvents.push(e.data.kind));}");
                        string[] files = ((System.Collections.IEnumerable)c["paths"]).Cast<string>().ToArray();
                        if (files.Length != 0)
                        {
                            Point point = await DropPoint(core, c);
                            if (target != null) await SendShellSelection(target, files, point);
                            else await SendBrowserInput(core, files, point);
                        }
                        await Wait(core, (string)c["after"]);
                        if (c.ContainsKey("advance"))
                            await core.ExecuteScriptAsync("try { " + (string)c["advance"] +
                                "\n} catch(error) { window.probeError=String(error); }");
                        if (c.ContainsKey("done")) await Wait(core, (string)c["done"]);
                        if (c.ContainsKey("next")) await core.ExecuteScriptAsync((string)c["next"]);
                        if (c.ContainsKey("add_fixture")) {
                            var paths = ((System.Collections.IEnumerable)c["add_fixture"]).Cast<string>().ToArray();
                            File.Copy(paths[0], paths[1], false);
                        }
                        Console.WriteLine(args[3] + " " + (string)c["label"] + " PASS");
                    }
                    await Wait(view.CoreWebView2, "typeof mayReceiveDrop==='function' && mayReceiveDrop()");
                    await view.CoreWebView2.ExecuteScriptAsync("$('help-dialog').showModal()");
                    result = 0;
                }
                catch (Exception ex) {
                    Console.Error.WriteLine(ex.ToString());
                    if (args[3] == "exit") form.Close();
                }
                finally {
                    if (composition != null) composition.Close();
                    if (args[3] != "exit") form.Close();
                }
            };
            Application.Run(form);
        }
        return result;
    }
}
