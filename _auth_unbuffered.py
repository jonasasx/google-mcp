"""Unbuffered wrapper for google-mcp auth — prints URL to a file immediately."""
import subprocess, sys, re

proc = subprocess.Popen(
    [sys.executable, "server.py", "auth", "--account", sys.argv[1], "--email", sys.argv[2]],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, bufsize=1,
)

url_file = "_auth_url.txt"
for line in proc.stdout:
    line = line.rstrip()
    print(line, flush=True)
    if "accounts.google.com" in line:
        # Extract URL
        m = re.search(r'https://accounts\.google\.com\S+', line)
        if m:
            with open(url_file, "w") as f:
                f.write(m.group(0))

proc.wait()
sys.exit(proc.returncode)
