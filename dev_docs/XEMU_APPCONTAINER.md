# xemu and AppContainer

Status (2026-12-02): disabled by default, enableable per profile through the container override. The Emulators page sandbox toggle returns 422 for any emulator whose descriptor has container_enabled = false. Job Object limits still apply. Labels: C = confirmed, I = inferred, G = guess.

Tested on Windows 11 25H2 (build 26200.9974), xemu 0.8.136 (SDL 3.4.10, statically linked), regular AppContainer, no hand-made grants.

## Failure 1: drive-root free-space probe
- C: QEMU's raw_probe_alignment (block/file-win32.c) calls GetDiskFreeSpace on the root of the image's drive, ignores the result, and copies an uninitialized sector size. A failed call leaves request_alignment at 0 and trips the power-of-2 assertion in block.c, exit code 3.
- C: inside the container, opening C:\ is denied (0xC0000022); the default root ACL has no container or ALL APPLICATION PACKAGES entry. The same open succeeds unsandboxed.
- C: the root queried is per drive (an image on D: queries D:\). Paths starting with two backslashes skip the probe and fall back to 512.
- C: upstream QEMU master has the same code. No xemu option skips the probe.
- C: granting the container SID read and execute on the drive root (admin, per drive) gets past this failure. Peach does not do this.
- I: because the sector size is uninitialized, an older build may have passed by luck, or a hand grant existed on the original dev machine.
- C: on a fresh non-admin machine this is the first failure reached. Failure 2 appears only after it is bypassed.

## Failure 2: XInput freeze
- Reached only after failure 1 is bypassed. Inside the container with XInput enabled (the default), the launch freezes. A connected pad is not required (user-observed).
- C: the main thread blocks in xemu.exe, XInput1_4.dll, deviceaccess.dll, then COM activation of CLSID {2593F8B9-4EAF-457C-B68A-50F6B8EA6B54} (PerAppRuntimeBroker, served by RuntimeBroker.exe). The process stays unresponsive until killed.
- C: SDL_XINPUT_ENABLED=0 removes the freeze but SDL then finds no controller, so it is not an acceptable fix.
- Not seen with the container off.

## Ruled out
- DCOM launch permission (I): the AppID grants ALL APPLICATION PACKAGES local activation, and no DistributedCOM 10016 event matches the freeze days.
- Capabilities (C): the capability SID in the DCOM ACLs is lpacCom. A regular container does not need it.
- DirectInput (C): inside the container, HKCU\System\CurrentControlSet\Control\MediaProperties\PrivateProperties\DirectInput is denied. The key is owned by Administrators and ordinary users lack WRITE_DAC, so a grant needs admin.
- RawInput and HIDAPI (I): RawInput found no pad with XInput off. HIDAPI skips IG_ devices.
- Code regression (C): SDL's Windows joystick sources are unchanged in substance between 3.4.2 and 3.4.10, and xemu's input and block code are identical between 0.8.134 and 0.8.136.

## Not tested
- SDL_JOYSTICK_WGI=1 with XInput off (WGI is off by default in SDL3).
- A symbolized stack of the frozen thread.
- Whether a pad works in Xenia's container.

## Parked fixes
- Pass image paths as backslash-form \\?\C:\... paths (skips failure 1, no admin). G end to end: whether xemu's pre-check accepts that form.
- Upstream QEMU patch to check the GetDiskFreeSpace result.
- wincage capability or registry-grant support: not indicated by the evidence.

## Re-enabling
Set the per-profile container_enabled override to true through POST or PATCH /profiles (owner or admin only). No UI shows the toggle for xemu, and the Emulators page toggle returns 422 for descriptor-disabled emulators. Expect failure 1 on any drive where images live unless that drive root is granted, and failure 2 as soon as failure 1 is bypassed, because XInput is on by default.
