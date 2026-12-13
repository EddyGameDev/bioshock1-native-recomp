#!/usr/bin/env python3
"""Prepare and apply rexglue-v0.0.7-audio-deadlock-fix.patch + Korean 54540822 XAudio2 event addresses."""
import pathlib
import subprocess
import sys

sdk_dir = pathlib.Path(sys.argv[1])
patch_src = pathlib.Path("patches/rexglue-v0.0.7-audio-deadlock-fix.patch")

raw = patch_src.read_bytes()
if raw.startswith(b"\xef\xbb\xbf"):
    raw = raw[3:]
text = raw.replace(b"\r\n", b"\n").decode("utf-8", errors="replace")

# Filter out submodule dirty-commit diffs (thirdparty/*) except thirdparty/CMakeLists.txt
parts = text.split("diff --git ")
kept = [parts[0]]
for p in parts[1:]:
    hdr = p.splitlines()[0]
    if "Subproject commit" in p or (hdr.startswith("a/thirdparty/") and not hdr.startswith("a/thirdparty/CMakeLists.txt")):
        continue
    kept.append("diff --git " + p)

clean_patch = pathlib.Path("/tmp/audio_fix.patch")
clean_patch.write_text("".join(kept), encoding="utf-8", newline="\n")

res = subprocess.run(
    ["git", "-C", str(sdk_dir), "apply", "--reject", "--whitespace=nowarn", str(clean_patch)],
    capture_output=True,
    text=True,
)
print("git apply rc:", res.returncode)
if res.stdout:
    print(res.stdout)
if res.stderr:
    print(res.stderr)

# Ensure kAndroid exists in native_window.h
nw = sdk_dir / "include/rex/platform/native_window.h"
nw_txt = nw.read_text(encoding="utf-8")
if "kAndroid" not in nw_txt:
    nw_txt = nw_txt.replace("kX11,", "kX11,\n    kAndroid,", 1)
    nw.write_text(nw_txt, encoding="utf-8", newline="\n")
    print("Added kAndroid to native_window.h")

# Provide stub include/rex/main_android.h (not tracked in upstream git diff)
main_android_h = sdk_dir / "include/rex/main_android.h"
if not main_android_h.exists():
    main_android_h.write_text("#pragma once\n#include <rex/platform.h>\n", encoding="utf-8", newline="\n")
    print("Created stub include/rex/main_android.h")

# Provide link-stub src/base/fiber_android.cpp (librexbase.so is NOT shipped; APK keeps its original librexbase.so)
fiber_cpp = sdk_dir / "src/base/fiber_android.cpp"
if not fiber_cpp.exists():
    fiber_inc = None
    for f in (sdk_dir / "include").rglob("*.h"):
        if "ConvertCurrentThread" in f.read_text(encoding="utf-8", errors="ignore"):
            rel = f.relative_to(sdk_dir / "include").as_posix()
            fiber_inc = f"#include <{rel}>"
            break
    assert fiber_inc, "Could not find header declaring Fiber::ConvertCurrentThread!"
    fiber_cpp.write_text(
        f"""{fiber_inc}
namespace rex::platform {{
Fiber* Fiber::ConvertCurrentThread() {{ return nullptr; }}
Fiber* Fiber::Create(size_t, void (*)(void*), void*) {{ return nullptr; }}
void Fiber::Destroy() {{}}
void Fiber::SwitchTo(Fiber*) {{}}
Fiber* Fiber::GetCurrent() {{ return nullptr; }}
}}  // namespace rex::platform
""",
        encoding="utf-8",
        newline="\n",
    )
    print(f"Created stub src/base/fiber_android.cpp using {fiber_inc}")

# Extend XAudio2 deadlock recovery in xboxkrnl_threading.cpp to handle BOTH:
#   World  (545407D8): trigger=0x82b2cd90, reply=0x82b2cd80, stop=0x82b2cd5c
#   Korea  (54540822): trigger=0x82b2cdb0, reply=0x82b2cda0, stop=0x82b2cd7c
thr = sdk_dir / "src/kernel/xboxkrnl/xboxkrnl_threading.cpp"
txt = thr.read_text(encoding="utf-8")

old1 = """  if (addr == 0x82b2cd90u) {
    auto* t = KernelThread::GetCallingThread();
    if (t && t->GetName().starts_with("Audio Worker")) {
      // Clear any stale reply signal on 0x82b2cd80 left over from the old XAudio2 mix thread
      // exiting during intro -> Main Menu teardown, before waking the new mix thread!
      if (Pinned<EventObject> reply(
              kernel::GetCurrent().GetObjectTable().GetByAddress(0x82b2cd80u));
          reply) {
        reply->Reset();
      }
    }
  }"""

new1 = """  if (addr == 0x82b2cd90u || addr == 0x82b2cdb0u) {
    auto* t = KernelThread::GetCallingThread();
    if (t && t->GetName().starts_with("Audio Worker")) {
      // Clear any stale reply signal left over from the old XAudio2 mix thread
      // (World 545407D8: 0x82b2cd80, Korea 54540822: 0x82b2cda0).
      const u32 reply_addr = (addr == 0x82b2cdb0u) ? 0x82b2cda0u : 0x82b2cd80u;
      if (Pinned<EventObject> reply(
              kernel::GetCurrent().GetObjectTable().GetByAddress(reply_addr));
          reply) {
        reply->Reset();
      }
    }
  }"""

old2 = "    const bool is_bs1_xaudio_sync = (count == 2 && obj0 == 0x82b2cd80u && obj1 == 0x82b2cd5cu);"
new2 = """    const u32 bs1_xaudio_trigger =
        (count == 2 && obj0 == 0x82b2cd80u && obj1 == 0x82b2cd5cu)   ? 0x82b2cd90u
        : (count == 2 && obj0 == 0x82b2cda0u && obj1 == 0x82b2cd7cu) ? 0x82b2cdb0u
                                                                      : 0u;
    const bool is_bs1_xaudio_sync = (bs1_xaudio_trigger != 0u);"""

old3 = """        KeSetEvent(0x82b2cd90u, 1, 0);
        if (timeouts == 1 || timeouts == 20) {
          char buf[200];
          std::snprintf(buf, sizeof(buf),
                        "APU-RECOVER: WaitMultiple timeout #%u on {0x%08x, 0x%08x}, re-signaled 0x82b2cd90",
                        timeouts, obj0, obj1);"""

new3 = """        KeSetEvent(bs1_xaudio_trigger, 1, 0);
        if (timeouts == 1 || timeouts == 20) {
          char buf[200];
          std::snprintf(buf, sizeof(buf),
                        "APU-RECOVER: WaitMultiple timeout #%u on {0x%08x, 0x%08x}, re-signaled 0x%08x",
                        timeouts, obj0, obj1, bs1_xaudio_trigger);"""

assert old1 in txt, "old1 not found in xboxkrnl_threading.cpp"
assert old2 in txt, "old2 not found in xboxkrnl_threading.cpp"
assert old3 in txt, "old3 not found in xboxkrnl_threading.cpp"
txt = txt.replace(old1, new1, 1).replace(old2, new2, 1).replace(old3, new3, 1)

# Upstream ReXGlue fix a22bd97: wake a waiting writer when an exclusive owner releases a RWLock.
rw_old = """  }

  auto readers_entry_count = --lock_ptr->readers_entry_count;
  if (readers_entry_count) {"""
rw_new = """  } else if (--lock_ptr->readers_entry_count) {"""
assert rw_old in txt, "ExReleaseReadWriteLock target not found in xboxkrnl_threading.cpp"
txt = txt.replace(rw_old, rw_new, 1)

thr.write_text(txt, encoding="utf-8", newline="\n")
print("Patched xboxkrnl_threading.cpp (Korean XAudio2 + upstream a22bd97 RWLock fix)!")

# Upstream ReXGlue fix a114a9b: yield on a zero delay at normal guest priority instead of
# sleeping 100us on POSIX/Android hosts (where ThreadPriority::kBelowNormal == +8).
kthr = sdk_dir / "src/kernel/kernel_thread.cpp"
ktxt = kthr.read_text(encoding="utf-8")
delay_old = "if (priority_ <= rex::platform::ThreadPriority::kBelowNormal) {"
delay_new = "if (priority_ < 0) {"
assert delay_old in ktxt, "KernelThread::Delay target not found in kernel_thread.cpp"
ktxt = ktxt.replace(delay_old, delay_new, 1)
kthr.write_text(ktxt, encoding="utf-8", newline="\n")
print("Patched kernel_thread.cpp (upstream a114a9b POSIX zero-delay yield fix)!")

# Upstream ReXGlue fix 5b8e119: keep raw physical view writable when alias pages are protected.
mem_cpp = sdk_dir / "src/kernel/memory.cpp"
mtxt = mem_cpp.read_text(encoding="utf-8")
m_helper_anchor = "u32 FromPageAccess(rex::memory::PageAccess protect) {"
m_helper_add = """static bool IsRawPhysicalView(const BaseHeap& heap) {
  return heap.GetHeapType() == kernel::HeapType::kGuestPhysical && heap.GetHeapBase() == 0;
}

static rex::memory::PageAccess HostAccessFor(const BaseHeap& heap, u32 protect) {
  return IsRawPhysicalView(heap) ? rex::memory::PageAccess::kReadWrite : ToPageAccess(protect);
}

u32 FromPageAccess(rex::memory::PageAccess protect) {"""
assert m_helper_anchor in mtxt, "FromPageAccess anchor not found in memory.cpp"
mtxt = mtxt.replace(m_helper_anchor, m_helper_add, 1)

m_sync_old = """bool BaseHeap::SyncHostPageAccess(u32 start_page_number, u32 end_page_number) {
  const u32 host_page_size = memory_->system_page_size_;
  if (page_size_ >= host_page_size) {"""
m_sync_new = """bool BaseHeap::SyncHostPageAccess(u32 start_page_number, u32 end_page_number) {
  const u32 host_page_size = memory_->system_page_size_;
  if (page_size_ >= host_page_size || IsRawPhysicalView(*this)) {"""
assert m_sync_old in mtxt, "SyncHostPageAccess anchor not found in memory.cpp"
mtxt = mtxt.replace(m_sync_old, m_sync_new, 1)

m_alloc_old = "page_count << page_size_shift_, alloc_type, ToPageAccess(protect));"
m_alloc_new = "page_count << page_size_shift_, alloc_type, HostAccessFor(*this, protect));"
assert mtxt.count(m_alloc_old) == 2, f"Expected 2 alloc ToPageAccess calls, got {mtxt.count(m_alloc_old)}"
mtxt = mtxt.replace(m_alloc_old, m_alloc_new)

m_rel_old = "if (GetRuntimeSettings().protect_on_release.Get()) {"
m_rel_new = "if (GetRuntimeSettings().protect_on_release.Get() && !IsRawPhysicalView(*this)) {"
assert mtxt.count(m_rel_old) == 2, f"Expected 2 protect_on_release guards, got {mtxt.count(m_rel_old)}"
mtxt = mtxt.replace(m_rel_old, m_rel_new)

m_prot_old = """  // Guest pages smaller than host pages are reconciled after the page table update.
  if (page_size_ >= memory_->system_page_size_) {"""
m_prot_new = """  // Guest pages smaller than host pages are reconciled after the page table update.
  if (page_size_ >= memory_->system_page_size_ && !IsRawPhysicalView(*this)) {"""
assert m_prot_old in mtxt, "ProtectLocked anchor not found in memory.cpp"
mtxt = mtxt.replace(m_prot_old, m_prot_new, 1)
mem_cpp.write_text(mtxt, encoding="utf-8", newline="\n")
print("Patched memory.cpp (upstream 5b8e119 raw physical view writable fix)!")

# Upstream ReXGlue fixes 1266bae (64-bit NtRemoveIoCompletion timeout) & 0eec4fa (NtOpenFile share_access).
io_cpp = sdk_dir / "src/kernel/xboxkrnl/xboxkrnl_io.cpp"
itxt = io_cpp.read_text(encoding="utf-8")
io_to_old = "timeout ? static_cast<u32>(*timeout) : static_cast<u64>(std::numeric_limits<i64>::min());"
io_to_new = "timeout ? static_cast<u64>(*timeout) : static_cast<u64>(std::numeric_limits<i64>::min());"
assert io_to_old in itxt, "NtRemoveIoCompletion timeout target not found"
itxt = itxt.replace(io_to_old, io_to_new, 1)

io_open_old = """u32 NtOpenFile_entry(MappedU32 handle_out, u32 desired_access,
                     GuestPtrT<X_OBJECT_ATTRIBUTES> object_attrs,
                     GuestPtrT<X_IO_STATUS_BLOCK> io_status_block, u32 open_options) {
  return NtCreateFile_entry(handle_out, desired_access, object_attrs, io_status_block, nullptr, 0,
                            0, std::to_underlying(filesystem::Disposition::kOpen), open_options);
}"""
io_open_new = """u32 NtOpenFile_entry(MappedU32 handle_out, u32 desired_access,
                     GuestPtrT<X_OBJECT_ATTRIBUTES> object_attrs,
                     GuestPtrT<X_IO_STATUS_BLOCK> io_status_block, u32 share_access,
                     u32 open_options) {
  return NtCreateFile_entry(handle_out, desired_access, object_attrs, io_status_block, nullptr, 0,
                            share_access, std::to_underlying(filesystem::Disposition::kOpen),
                            open_options);
}"""
assert io_open_old in itxt, "NtOpenFile_entry target not found"
itxt = itxt.replace(io_open_old, io_open_new, 1)
io_cpp.write_text(itxt, encoding="utf-8", newline="\n")
print("Patched xboxkrnl_io.cpp (upstream 1266bae + 0eec4fa)!")

# Upstream ReXGlue fix 0eec4fa part 2: X_FILE_BASIC_INFORMATION & NtSetInformationFile.
io_h = sdk_dir / "include/rex/kernel/types/io.h"
ihtxt = io_h.read_text(encoding="utf-8")
ioh_old = """struct X_FILE_BASIC_INFORMATION {
  be_u64 creation_time;
  be_u64 last_access_time;
  be_u64 last_write_time;
  be_u64 change_time;
  be_u64 attributes;
};"""
ioh_new = """struct X_FILE_BASIC_INFORMATION {
  be_u64 creation_time;
  be_u64 last_access_time;
  be_u64 last_write_time;
  be_u64 change_time;
  be_u32 attributes;
  be_u32 padding;
};"""
assert ioh_old in ihtxt, "X_FILE_BASIC_INFORMATION target not found"
ihtxt = ihtxt.replace(ioh_old, ioh_new, 1)
io_h.write_text(ihtxt, encoding="utf-8", newline="\n")

io_info_cpp = sdk_dir / "src/kernel/xboxkrnl/xboxkrnl_io_info.cpp"
iitxt = io_info_cpp.read_text(encoding="utf-8")
ii_old = """      bool basic_result = true;
      if (times.create || times.access || times.write) {
        basic_result &= file->file->SetTimes(times).has_value();
      }
      basic_result &= file->file
                          ->SetAttributes(static_cast<filesystem::FileAttributes>(
                              static_cast<u32>(info->attributes)))
                          .has_value();
      if (!basic_result) {"""
ii_new = """      constexpr u32 kDirectoryAttribute =
          std::to_underlying(filesystem::FileAttributes::kDirectory);
      if ((info->attributes & kDirectoryAttribute) &&
          !(std::to_underlying(file->file->GetInfo().attributes) & kDirectoryAttribute)) {
        result = X_STATUS_INVALID_PARAMETER;
        break;
      }
      if ((times.create || times.access || times.write) &&
          !file->file->SetTimes(times).has_value()) {"""
assert ii_old in iitxt, "NtSetInformationFile XFileBasicInformation target not found"
iitxt = iitxt.replace(ii_old, ii_new, 1)
io_info_cpp.write_text(iitxt, encoding="utf-8", newline="\n")
print("Patched io.h + xboxkrnl_io_info.cpp (upstream 0eec4fa)!")

# Upstream ReXGlue fix c170d3f: read 12-byte XMA_LOOP_DATA in XMASetLoopData_entry.
xma_h = sdk_dir / "src/kernel/xma/context.h"
xhtxt = xma_h.read_text(encoding="utf-8")
xh_ns = "namespace rex::kernel {\n"
xh_loop = """namespace rex::kernel {

struct XMA_LOOP_DATA {
  be_u32 loop_start;
  be_u32 loop_end;
  u8 loop_count;
  u8 loop_subframe_end;
  u8 loop_subframe_skip;
};
REX_STATIC_ASSERT_SIZE(XMA_LOOP_DATA, 12);
"""
assert xh_ns in xhtxt, "namespace rex::kernel not found in xma/context.h"
xhtxt = xhtxt.replace(xh_ns, xh_loop, 1)
xh_m_anchor = "  bool IsInputBufferValid(u8 buffer_index) const {"
xh_m_add = """  void SetLoopData(const XMA_LOOP_DATA& loop_data) {
    loop_start = loop_data.loop_start;
    loop_end = loop_data.loop_end;
    loop_count = loop_data.loop_count;
    loop_subframe_end = loop_data.loop_subframe_end;
    loop_subframe_skip = loop_data.loop_subframe_skip;
  }

  bool IsInputBufferValid(u8 buffer_index) const {"""
assert xh_m_anchor in xhtxt, "IsInputBufferValid anchor not found in xma/context.h"
xhtxt = xhtxt.replace(xh_m_anchor, xh_m_add, 1)
xma_h.write_text(xhtxt, encoding="utf-8", newline="\n")

xma_cpp = sdk_dir / "src/kernel/xboxkrnl/xboxkrnl_audio_xma.cpp"
xctxt = xma_cpp.read_text(encoding="utf-8")
xc_struct_old = """struct XMA_LOOP_DATA {
  be_u32 loop_start;
  be_u32 loop_end;
  u8 loop_count;
  u8 loop_subframe_end;
  u8 loop_subframe_skip;
};
REX_STATIC_ASSERT_SIZE(XMA_LOOP_DATA, 12);

"""
assert xc_struct_old in xctxt, "XMA_LOOP_DATA struct not found in xboxkrnl_audio_xma.cpp"
xctxt = xctxt.replace(xc_struct_old, "", 1)

xc_set_old = """u32 XMASetLoopData_entry(MappedVoid context_ptr, GuestPtrT<XMA_CONTEXT_DATA> loop_data) {
  XMA_CONTEXT_DATA context(context_ptr);

  context.loop_start = loop_data->loop_start;
  context.loop_end = loop_data->loop_end;
  context.loop_count = loop_data->loop_count;
  context.loop_subframe_end = loop_data->loop_subframe_end;
  context.loop_subframe_skip = loop_data->loop_subframe_skip;

  context.Store(context_ptr);

  return 0;
}"""
xc_set_new = """u32 XMASetLoopData_entry(MappedVoid context_ptr, GuestPtrT<XMA_LOOP_DATA> loop_data) {
  XMA_CONTEXT_DATA context(context_ptr);
  context.SetLoopData(*loop_data);
  context.Store(context_ptr);
  return 0;
}"""
assert xc_set_old in xctxt, "XMASetLoopData_entry target not found"
xctxt = xctxt.replace(xc_set_old, xc_set_new, 1)
xma_cpp.write_text(xctxt, encoding="utf-8", newline="\n")
print("Patched xma/context.h + xboxkrnl_audio_xma.cpp (upstream c170d3f)!")
