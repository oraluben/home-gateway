# Third-party software

The appliance scripts are MIT licensed. Bundled programs retain their own licenses.

| Component | Version | License | Corresponding upstream source |
| --- | --- | --- | --- |
| Mihomo | v1.19.32 | GPL-3.0 | https://github.com/MetaCubeX/mihomo/tree/v1.19.32 |
| MetaCubeXD | v1.273.1 | MIT | https://github.com/MetaCubeX/metacubexd/tree/v1.273.1 |
| OpenConnect | Installed from the target's Ubuntu packages | LGPL-2.1 | https://www.infradead.org/openconnect/ |
| Ubuntu packages | Installed with apt on the target | Individual package licenses | /usr/share/doc/*/copyright |

`fetch-artifacts.py` includes the Mihomo and dashboard license notices in the installed
gateway tree. No upstream program is modified. This repository publishes gateway source;
it does not publish prebuilt third-party binaries. Before distributing an installation
or derived package, provide the corresponding sources and notices required by the
included packages' licenses.
