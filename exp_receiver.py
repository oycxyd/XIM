"""
Run on the instrument (MassLynx) PC:   python exp_receiver.py --dir "C:/MassLynx/Default.pro/Acqudb" --port 5001
Receives files from Exp.send_file / Exp.send_exp, verifies SHA-256, replies "OK <sha256>".
Allow the port through Windows Firewall (inbound TCP) on this PC.
"""
import argparse, hashlib, json, os, socket, struct

def recv_exact(conn, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(min(65536, n - len(buf)))
        if not chunk:
            raise ConnectionError("connection closed early")
        buf += chunk
    return bytes(buf)

def serve(directory, host="0.0.0.0", port=5001, overwrite=False, allowed_ext=(".exp",), once=False):
    os.makedirs(directory, exist_ok=True)
    with socket.socket() as srv:
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((host, port)); srv.listen(1)
        print(f"[*] Listening on {host}:{port}, saving to {directory}")
        while True:
            conn, addr = srv.accept()
            with conn:
                try:
                    conn.settimeout(30)
                    hlen = struct.unpack(">I", recv_exact(conn, 4))[0]
                    if hlen > 65536:
                        raise ValueError("header too large")
                    hdr = json.loads(recv_exact(conn, hlen))
                    name = os.path.basename(hdr["name"])          # no paths from the sender
                    if allowed_ext and not name.lower().endswith(tuple(allowed_ext)):
                        raise ValueError(f"extension not allowed: {name}")
                    data = recv_exact(conn, int(hdr["size"]))
                    sha = hashlib.sha256(data).hexdigest()
                    if sha != hdr["sha256"]:
                        raise ValueError("checksum mismatch")
                    path = os.path.join(directory, name)
                    if os.path.exists(path) and not overwrite:
                        root, ext = os.path.splitext(path); k = 1
                        while os.path.exists(f"{root}_{k}{ext}"):
                            k += 1
                        path = f"{root}_{k}{ext}"
                    tmp = path + ".part"
                    with open(tmp, "wb") as f:
                        f.write(data)
                    os.replace(tmp, path)
                    conn.sendall(f"OK {sha}".encode())
                    print(f"[+] {addr[0]}: saved {path} ({len(data)} bytes)")
                except Exception as e:
                    print(f"[-] {addr[0]}: {e}")
                    try:
                        conn.sendall(f"ERR {e}".encode())
                    except Exception:
                        pass
            if once:
                return

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True); ap.add_argument("--port", type=int, default=5001)
    ap.add_argument("--host", default="0.0.0.0"); ap.add_argument("--overwrite", action="store_true")
    a = ap.parse_args()
    serve(a.dir, a.host, a.port, a.overwrite)
