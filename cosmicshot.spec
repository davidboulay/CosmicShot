# CosmicShot RPM spec (Fedora / RHEL-family / openSUSE).
# Built by build-rpm.sh, which passes the version from cosmicshot/config.py:
#   rpmbuild --define "pkgver X.Y.Z" -ba cosmicshot.spec
%{!?pkgver: %global pkgver 0.0.0}

Name:           cosmicshot
Version:        %{pkgver}
Release:        1%{?dist}
Summary:        Screenshot and screen-recording tool for COSMIC/Wayland
BuildArch:      noarch

License:        MIT
URL:            https://github.com/davidboulay/CosmicShot
Source0:        cosmicshot-%{version}.tar.gz

BuildRequires:  python3-devel
BuildRequires:  python3-pillow
Requires:       python3
Requires:       python3-gobject
Requires:       python3-cairo
# cairo's typelib; nothing else here pulls it in
Requires:       gobject-introspection
Requires:       gtk3
Requires:       gtk-layer-shell
Requires:       python3-pillow
Requires:       python3-requests
Requires:       wl-clipboard
# cosmic-screenshot ships with the COSMIC desktop itself (cosmic-session /
# cosmic-comp); it is not a separately packaged dependency.
Recommends:     libayatana-appindicator-gtk3
Recommends:     python3-gstreamer1
Recommends:     pipewire-gstreamer
Recommends:     gstreamer1-plugins-good
Recommends:     gstreamer1-vaapi
Recommends:     gstreamer1-plugins-bad-free
Suggests:       gstreamer1-libav
Suggests:       gcc
Suggests:       wayland-devel
Suggests:       wayland-protocols-devel

%description
CosmicShot is a fast screenshot and screen-recording tool for the COSMIC
desktop (Pop!_OS) and other Wayland compositors. Region / screen / window
capture, an annotation editor (arrows, text, shapes, blur, highlight, crop),
scrolling screenshots, MP4 screen recording (with optional audio), a pinned
floating preview, a panel tray icon, and a settings panel with one-click
updates and global shortcuts.

%prep
%setup -q -n cosmicshot-%{version}

%build
# Nothing to build: pure Python.

%install
mkdir -p %{buildroot}%{_datadir}/%{name}/%{name}
cp -r cosmicshot/* %{buildroot}%{_datadir}/%{name}/%{name}/
rm -rf %{buildroot}%{_datadir}/%{name}/%{name}/__pycache__

mkdir -p %{buildroot}%{_bindir}
cat > %{buildroot}%{_bindir}/%{name} <<'BINEOF'
#!/usr/bin/env bash
# /usr/bin/python3 on purpose: the dependencies are distro packages.
export PYTHONPATH="%{_datadir}/%{name}${PYTHONPATH:+:$PYTHONPATH}"
exec /usr/bin/python3 -m cosmicshot "$@"
BINEOF
chmod 0755 %{buildroot}%{_bindir}/%{name}

mkdir -p %{buildroot}%{_datadir}/applications
cp data/cosmicshot.desktop %{buildroot}%{_datadir}/applications/cosmicshot.desktop

mkdir -p %{buildroot}%{_sysconfdir}/xdg/autostart
cat > %{buildroot}%{_sysconfdir}/xdg/autostart/cosmicshot-tray.desktop <<'AUTOSTART'
[Desktop Entry]
Type=Application
Name=CosmicShot Tray
Comment=CosmicShot panel icon with a capture menu
Exec=cosmicshot tray
Icon=cosmicshot
Terminal=false
X-GNOME-Autostart-enabled=true
NoDisplay=true
AUTOSTART

# Themed icons in several sizes (falls back to the raw PNG without Pillow).
for sz in 16 24 32 48 64 128 256 512; do
    d="%{buildroot}%{_datadir}/icons/hicolor/${sz}x${sz}/apps"
    mkdir -p "$d"
    python3 -c "import sys; from PIL import Image; Image.open(sys.argv[1]).convert('RGBA').resize((int(sys.argv[3]), int(sys.argv[3])), Image.LANCZOS).save(sys.argv[2])" data/cosmicshot.png "$d/cosmicshot.png" $sz 2>/dev/null || cp data/cosmicshot.png "$d/cosmicshot.png"
done

%files
%license LICENSE
%doc README.md
%{_bindir}/%{name}
%{_datadir}/%{name}/
%{_datadir}/applications/cosmicshot.desktop
%config(noreplace) %{_sysconfdir}/xdg/autostart/cosmicshot-tray.desktop
%{_datadir}/icons/hicolor/*/apps/cosmicshot.png

%changelog
* Wed Dec 23 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.12.0-1
- In-app updates install the package this system uses, with dnf on Fedora
- Require gobject-introspection: CosmicShot didn't start on minimal installs
- Captures no longer leave a copy behind in /tmp

* Wed Dec 23 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.11.0-1
- Settings > Capture & Editor: copy automatically on capture, notifications,
  default tool, and remembering the last color and thickness (by Abhishumat)
- Changing a setting no longer undoes one saved by another CosmicShot window
- Notifications also work on systems without notify-send

* Wed Dec 23 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.10.0-1
- Recent screenshots: reopen the last captures, annotations included, from the
  panel menu or the editor; Settings sets how many are kept (10 by default)
- KDE Plasma: canceling a window capture frees CosmicShot at once (was 5 s), and
  a capture requested meanwhile starts by itself
- KDE Plasma: no more spinning CosmicShot entry in the taskbar for 5 s after a
  canceled capture; existing shortcuts are updated when the tray starts
- Anonymous usage stats, on by default; Settings > Privacy turns them off

* Fri Nov 13 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.9.2-1
- Settings > Saving: option to choose the file name and location on every Save
- Settings > Saving: pick the screenshot folder without editing config.json

* Fri Nov 13 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.9.1-1
- Ellipses and step markers no longer draw a stray line to a text label

* Thu Nov 12 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.9.0-1
- KDE Plasma: shortcuts recorded in Settings are registered with KDE and work right away
- COSMIC: shortcuts with Shift + a number or symbol now trigger (#7)
- Settings shows shortcut errors and confirmations right under the shortcut

* Tue Nov 10 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.8.0-1
- Editor sizes to the screen it opens on; compact toolbar
- A minimized editor no longer blocks the next capture
- Redesigned editor and Settings; new spotlight and hand icons
- Easier sliders (full-knob hit area, finer low values)

* Tue Nov 10 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.7.0-1
- KDE Plasma support: capture through Spectacle (native resolution, no portal
  prompt); editor never upscales on Plasma

* Sat Oct 24 2026 David Boulay <89959743+davidboulay@users.noreply.github.com> - 1.6.0-1
- Version now comes from build-rpm.sh (cosmicshot/config.py); fixed Fedora
  package names; launcher pins /usr/bin/python3

* Wed Aug 26 2026 Sebs - 1.5.0-1
- Initial RPM package
