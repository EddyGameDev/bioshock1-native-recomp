#!/usr/bin/env python3
"""Kernel events that keep their wakes (BioShock world texture streaming). librexkernel only.

ReXGlue v0.11.0 pulses an event through the host PosixEvent::Pulse (librexbase), which sets the
event, yields, sleeps 10 us and resets it. A guest thread blocked on the event has to be woken,
scheduled and take the event's lock inside those 10 us, which on Android it almost never does,
so the pulse is lost. BioShock's main thread pulses the File Streaming thread's event about 60
times a second; on the RP Duo that thread woke once every 1-9 s (BSIO trace), and world textures
stayed low resolution for 30-60 s after a load.

librexbase.so cannot be replaced in the APK, so the kernel does the pulse itself. It counts the
guest threads blocked on each host wait handle (in Wait, SignalAndWait and WaitMultiple), and
EventObject::Pulse then behaves like Windows' PulseEvent:
  - nobody waiting: nothing happens;
  - auto-reset: the event is set and the one waiter that wakes takes it (its wait resets it);
  - manual-reset: the event stays set until the threads waiting at the pulse have woken (at most
    2 ms), then it is reset.

EventObject::Set / Reset: on the Xbox 360 a set event satisfies the threads blocked on it at once,
so a reset right after cannot take the wake back. Here a blocked thread only wakes when it runs
and sees the event set; BioShock's main thread sets the File Streaming event (NtSetEvent) and
resets it before that thread runs. Set therefore records how many wakes it owes (every blocked
thread for a manual-reset event, one for an auto-reset event), each thread that stops waiting
pays one, and Reset waits (at most 2 ms) only while wakes are still owed.

Measured on the RP Duo (BSIO trace, 2026-12-13): world textures sharp 2-3 s after a load instead
of 46-62 s; 59.8 FPS standing, APU to=0, AUDIO stalled=0.
BS1_OLD_PULSE=1 / BS1_OLD_RESET=1 in the environment restore the old pulse / reset.
"""
import sys
from pathlib import Path

sdk = Path(sys.argv[1])

HEADER = r'''// Guest waiters per host wait handle, for EventObject Pulse/Set/Reset (BioShock texture streaming).
#pragma once

#include <cstdlib>
#include <mutex>
#include <unordered_map>
#include <vector>

#include <rex/platform/sync.h>

namespace rex::kernel::bs_pulse {

struct Table {
  std::mutex m;
  struct Entry {
    int waiters = 0;
    int pending_wakes = 0;  // wakes a Set owes to threads blocked at that moment
  };
  std::unordered_map<const rex::platform::WaitHandle*, Entry> waiters;
};
inline Table& T() {
  static Table t;
  return t;
}

inline bool OldPulse() {
  static const bool old = [] {
    const char* v = std::getenv("BS1_OLD_PULSE");
    return v && v[0] == '1';
  }();
  return old;
}

inline int Waiters(const rex::platform::WaitHandle* h) {
  std::lock_guard lock(T().m);
  auto it = T().waiters.find(h);
  return it == T().waiters.end() ? 0 : it->second.waiters;
}

inline bool OldReset() {
  static const bool old = [] {
    const char* v = std::getenv("BS1_OLD_RESET");
    return v && v[0] == '1';
  }();
  return old;
}

// An event was set: a manual-reset event owes a wake to every thread blocked on it now, an
// auto-reset event to one of them (the first to wake takes the signal).
inline void MarkSet(const rex::platform::WaitHandle* h, bool manual_reset) {
  std::lock_guard lock(T().m);
  auto it = T().waiters.find(h);
  if (it == T().waiters.end() || it->second.waiters <= 0) return;
  it->second.pending_wakes = manual_reset ? it->second.waiters : 1;
}

// True while a Set still owes wakes to threads that have not stopped waiting.
inline bool WakePending(const rex::platform::WaitHandle* h) {
  std::lock_guard lock(T().m);
  auto it = T().waiters.find(h);
  return it != T().waiters.end() && it->second.pending_wakes > 0;
}

// Counts the calling thread as blocked on the handles for its lifetime.
class Scope {
 public:
  explicit Scope(const rex::platform::WaitHandle* h) { Add(h); }
  explicit Scope(const std::vector<rex::platform::WaitHandle*>& handles) {
    for (auto* h : handles) Add(h);
  }
  ~Scope() {
    std::lock_guard lock(T().m);
    for (int i = 0; i < count_; ++i) {
      auto it = T().waiters.find(handles_[i]);
      if (it == T().waiters.end()) continue;
      if (it->second.pending_wakes > 0) --it->second.pending_wakes;
      if (--it->second.waiters <= 0) T().waiters.erase(it);
    }
  }
  Scope(const Scope&) = delete;
  Scope& operator=(const Scope&) = delete;

 private:
  void Add(const rex::platform::WaitHandle* h) {
    if (!h || count_ == kMax) return;
    std::lock_guard lock(T().m);
    T().waiters[h].waiters++;
    handles_[count_++] = h;
  }
  static constexpr int kMax = 64;
  const rex::platform::WaitHandle* handles_[kMax] = {};
  int count_ = 0;
};

}  // namespace rex::kernel::bs_pulse
'''
(sdk / "src/kernel/bs_pulse.h").write_text(HEADER, encoding="utf-8", newline="\n")


def edit(rel, old, new):
    p = sdk / rel
    s = p.read_text(encoding="utf-8")
    assert s.count(old) == 1, f"{rel}: anchor found {s.count(old)} times:\n{old}"
    p.write_text(s.replace(old, new), encoding="utf-8", newline="\n")


OBJ = "src/kernel/object/object.cpp"
s = (sdk / OBJ).read_text(encoding="utf-8")
first_include = s.index("#include")
(sdk / OBJ).write_text(s[:first_include] + '#include "kernel/bs_pulse.h"\n' + s[first_include:],
                       encoding="utf-8", newline="\n")

# Wait: one object.
edit(OBJ,
     "  const auto timeout = TimeoutOf(opt_timeout);\n"
     "  KernelThread::CheckStop();\n"
     "  KernelThread::WriteKernelTime();\n"
     "  auto result = WaitGuest(\n"
     "      alertable, timeout,\n"
     "      [&](std::chrono::milliseconds left) {\n"
     "        return rex::platform::Wait(target.handle, true, left);\n",
     "  const auto timeout = TimeoutOf(opt_timeout);\n"
     "  KernelThread::CheckStop();\n"
     "  KernelThread::WriteKernelTime();\n"
     "  bs_pulse::Scope bs_waiting(target.handle);\n"
     "  auto result = WaitGuest(\n"
     "      alertable, timeout,\n"
     "      [&](std::chrono::milliseconds left) {\n"
     "        return rex::platform::Wait(target.handle, true, left);\n")

# SignalAndWait.
edit(OBJ,
     "  bool signaled = !signal.handle;\n",
     "  bs_pulse::Scope bs_waiting(wait.handle);\n"
     "  bool signaled = !signal.handle;\n")

# WaitMultiple.
edit(OBJ,
     "  if (!wait_type && wait_handles.empty()) {\n"
     "    return X_STATUS_SUCCESS;\n"
     "  }\n"
     "  const auto timeout = TimeoutOf(opt_timeout);\n",
     "  if (!wait_type && wait_handles.empty()) {\n"
     "    return X_STATUS_SUCCESS;\n"
     "  }\n"
     "  bs_pulse::Scope bs_waiting(wait_handles);\n"
     "  const auto timeout = TimeoutOf(opt_timeout);\n")

# EventObject::Pulse.
EV = "src/kernel/object/event_object.cpp"
edit(EV, "#include <rex/platform/sync.h>\n",
     "#include <rex/platform/sync.h>\n#include <thread>\n#include \"kernel/bs_pulse.h\"\n")
edit(EV,
     "i32 EventObject::Pulse() {\n  event->Pulse();\n  return 1;\n}\n",
     "i32 EventObject::Pulse() {\n"
     "  if (bs_pulse::OldPulse()) {\n"
     "    event->Pulse();\n"
     "    return 1;\n"
     "  }\n"
     "  // Like Windows' PulseEvent: release the threads waiting now and leave the event reset.\n"
     "  const rex::platform::WaitHandle* handle = event.get();\n"
     "  if (bs_pulse::Waiters(handle) == 0) {\n"
     "    return 1;  // nobody waiting: a pulse does nothing\n"
     "  }\n"
     "  event->Set();\n"
     "  if (!manual_reset) {\n"
     "    return 1;  // auto-reset: the waiter that wakes takes the signal and resets it\n"
     "  }\n"
     "  const auto until = std::chrono::steady_clock::now() + std::chrono::milliseconds(2);\n"
     "  while (bs_pulse::Waiters(handle) > 0 && std::chrono::steady_clock::now() < until) {\n"
     "    std::this_thread::yield();\n"
     "  }\n"
     "  event->Reset();\n"
     "  return 1;\n"
     "}\n")

# EventObject::Set / Reset (see the docstring).
edit(EV,
     "i32 EventObject::Set() {\n  event->Set();\n",
     "i32 EventObject::Set() {\n  bs_pulse::MarkSet(event.get(), manual_reset);\n  event->Set();\n")
edit(EV,
     "i32 EventObject::Reset() {\n  event->Reset();\n",
     "i32 EventObject::Reset() {\n"
     "  if (!bs_pulse::OldReset()) {\n"
     "    const rex::platform::WaitHandle* handle = event.get();\n"
     "    const auto until = std::chrono::steady_clock::now() + std::chrono::milliseconds(2);\n"
     "    while (bs_pulse::WakePending(handle) && std::chrono::steady_clock::now() < until) {\n"
     "      std::this_thread::yield();\n"
     "    }\n"
     "  }\n"
     "  event->Reset();\n")

print("Patched kernel events (Pulse wakes its waiters, Reset keeps owed wakes)!")
