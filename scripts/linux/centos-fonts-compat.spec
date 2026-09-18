Name:           wechat-points-noto-compat
Version:        1
Release:        1
Summary:        Map WeChat's generic Noto CJK requirement to CentOS 8 fonts
License:        MIT
BuildArch:      noarch
Provides:       google-noto-cjk-fonts
Requires:       google-noto-sans-cjk-ttc-fonts

%description
CentOS 8 splits Noto CJK into named TTC font packages. WeChat's vendor RPM
requires the generic google-noto-cjk-fonts capability. This dependency-only
package requires the real CentOS font package and provides that alias.
It installs no binaries and changes no system libraries.

%files
