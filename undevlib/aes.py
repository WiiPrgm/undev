"""AES-128-CBC decryption for reading retail Wii discs, without adding a dependency.

Uses the `cryptography` package if it's installed, otherwise the OpenSSL library that
Python itself ships with (libcrypto, loaded with ctypes): python.org's Windows builds keep
it next to _ssl.pyd, and Linux and macOS have it as a system library.
"""
import ctypes, ctypes.util, glob, os, sys


class AesUnavailable(Exception):
    pass


def _cryptography():
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    def run(key, iv, data, enc=False):
        c = Cipher(algorithms.AES(key), modes.CBC(iv))
        d = c.encryptor() if enc else c.decryptor()
        return d.update(data) + d.finalize()
    return run


def _libcrypto_paths():
    out = []
    if os.name == "nt":
        dirs = {os.path.join(sys.base_prefix, "DLLs"), os.path.join(sys.prefix, "DLLs"),
                os.path.dirname(sys.executable)}
        for mod in ("_ssl", "_hashlib"):
            try:
                m = __import__(mod)
                if getattr(m, "__file__", None):
                    dirs.add(os.path.dirname(m.__file__))
            except ImportError:
                pass
        for d in dirs:
            out += sorted(glob.glob(os.path.join(d, "libcrypto*.dll")), reverse=True)
    name = ctypes.util.find_library("crypto") or ctypes.util.find_library("libcrypto")
    if name:
        out.append(name)
    out += ["libcrypto.so.3", "libcrypto.so.1.1", "libcrypto.dylib"]
    return out


def _libcrypto():
    lib = None
    for p in _libcrypto_paths():
        try:
            lib = ctypes.CDLL(p)
            lib.EVP_aes_128_cbc
            break
        except (OSError, AttributeError):
            lib = None
    if lib is None:
        raise AesUnavailable("no libcrypto found")
    vp, cp, ip = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int
    lib.EVP_CIPHER_CTX_new.restype = vp
    lib.EVP_CIPHER_CTX_free.argtypes = [vp]
    lib.EVP_aes_128_cbc.restype = vp
    for f in ("EVP_DecryptInit_ex", "EVP_EncryptInit_ex"):
        getattr(lib, f).argtypes = [vp, vp, vp, cp, cp]
    for f in ("EVP_DecryptUpdate", "EVP_EncryptUpdate"):
        getattr(lib, f).argtypes = [vp, vp, ctypes.POINTER(ip), cp, ip]
    lib.EVP_CIPHER_CTX_set_padding.argtypes = [vp, ip]
    cipher = lib.EVP_aes_128_cbc()

    def run(key, iv, data, enc=False):
        init, update = ((lib.EVP_EncryptInit_ex, lib.EVP_EncryptUpdate) if enc else
                        (lib.EVP_DecryptInit_ex, lib.EVP_DecryptUpdate))
        if len(key) != 16 or len(iv) != 16 or len(data) % 16:
            raise ValueError("AES-128-CBC needs a 16-byte key and IV and whole 16-byte blocks")
        ctx = lib.EVP_CIPHER_CTX_new()
        try:
            if not init(ctx, cipher, None, bytes(key), bytes(iv)):
                raise ValueError("EVP init failed")
            lib.EVP_CIPHER_CTX_set_padding(ctx, 0)
            out = ctypes.create_string_buffer(len(data) + 16)
            n = ctypes.c_int(0)
            if not update(ctx, out, ctypes.byref(n), bytes(data), len(data)):
                raise ValueError("EVP update failed")
            return out.raw[:n.value]
        finally:
            lib.EVP_CIPHER_CTX_free(ctx)
    return run


_DEC = None
BACKEND = None


def backend(prefer=None):
    """(name, decrypt function). prefer='libcrypto' or 'cryptography' for tests."""
    global _DEC, BACKEND
    if _DEC and not prefer:
        return BACKEND, _DEC
    errors = []
    for name, make in (("cryptography", _cryptography), ("libcrypto", _libcrypto)):
        if prefer and name != prefer:
            continue
        try:
            fn = make()
        except Exception as e:
            errors.append("%s: %s" % (name, e))
            continue
        if not prefer:
            _DEC, BACKEND = fn, name
        return name, fn
    raise AesUnavailable("can't decrypt: no AES available (%s). Install it with: pip install cryptography"
                         % "; ".join(errors))


def cbc_decrypt(key, iv, data):
    return backend()[1](key, iv, data)


def cbc_encrypt(key, iv, data):
    """Only the tests need this (to make a synthetic retail disc)."""
    return backend()[1](key, iv, data, True)
