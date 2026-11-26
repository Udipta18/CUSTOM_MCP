Optional: put your corporate root CA certificate(s) here as PEM files with a .crt extension
(e.g. company-root-ca.crt) BEFORE running `docker build`. Only needed if the build or the
server fails with certificate errors (SSL: CERTIFICATE_VERIFY_FAILED) behind a TLS-inspecting
proxy. Export from Windows: certmgr.msc > Trusted Root Certification Authorities > right-click
the company root CA > All Tasks > Export > "Base-64 encoded X.509 (.CER)", then rename to .crt.
