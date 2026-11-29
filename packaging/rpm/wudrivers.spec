%global __brp_python_bytecompile %{nil}

Name:           wudrivers
Version:        0.2.1
Release:        1%{?dist}
Summary:        Download Windows Update driver bundles and install device-tree firmware

License:        MIT
URL:            https://github.com/birkskyum/wudrivers
Source0:        %{url}/archive/refs/tags/v%{version}/%{name}-%{version}.tar.gz

BuildArch:      noarch
BuildRequires:  python3 >= 3.11

Requires:       python3 >= 3.11
Recommends:     cabextract
Recommends:     zstd

%description
Find and download the driver bundle a PC maker publishes on Windows Update,
from Linux, and inspect, install, or retire missing device-tree firmware across
Linux distributions without requiring a Windows installation.

%prep
%autosetup -n %{name}-%{version}

%build
# Pure Python application, no compiled artifacts

%check
PYTHONPATH=src python3 -m unittest discover -s tests -v

%install
install -d %{buildroot}%{_datadir}/wudrivers/wudrivers
cp -a src/wudrivers/*.py %{buildroot}%{_datadir}/wudrivers/wudrivers/
install -d %{buildroot}%{_bindir}
cat > %{buildroot}%{_bindir}/wudrivers <<'EOF'
#!/usr/bin/python3
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, "/usr/share/wudrivers")
from wudrivers.cli import main

raise SystemExit(main())
EOF
chmod 0755 %{buildroot}%{_bindir}/wudrivers

%files
%license LICENSE
%doc README.md
%{_bindir}/wudrivers
%{_datadir}/wudrivers

%changelog
* Sun Nov 29 2026 Birk Skyum <birk.skyum@pm.me> - 0.2.1-1
- Add cross-distro packaging (Nix flake, RPM, DEB, AUR) and release workflow
* Sun Nov 29 2026 Birk Skyum <birk.skyum@pm.me> - 0.2.0-1
- Add cross-distro device-tree firmware list, install and retire commands
