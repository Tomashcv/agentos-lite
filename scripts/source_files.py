"""Path exclusions and bounded reads shared by local search features."""
import os
import re
import stat


SECRET = re.compile(r"(?:^|[._-])(?:secrets?|credentials?|private[-_]?keys?|passwords?)(?:$|[._-])", re.I)
SENSITIVE = re.compile(
    r"(?:^|[._-])(?:tokens?|api[-_]?keys?|wallets?|keystores?|id_(?:rsa|dsa|ecdsa|ed25519))"
    r"(?:$|[._-])|\.(?:pem|key|p12|pfx|jks|kdbx)$", re.I)


def sensitive_name(part):
    return bool(SECRET.search(part) or SENSITIVE.search(part))


def read_source(root_fd, path, max_bytes, *, single_link=False):
    """Bounded read beneath the opened root, without following symlinks."""
    fd = os.dup(root_fd)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        if not stat.S_ISREG(os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode):
            raise ValueError("Unsupported source")
        child = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(child, "rb") as source:
            before = os.fstat(source.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_size > max_bytes
                    or (single_link and before.st_nlink != 1)):
                raise ValueError("Unsupported source")
            data = source.read(max_bytes + 1)
            after = os.fstat(source.fileno())
            if (len(data) > max_bytes or b"\0" in data
                    or (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                    != (after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
                raise ValueError("Invalid or changing source")
            if single_link:
                current = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                if (not os.path.samestat(current, before) or current.st_nlink != 1
                        or (current.st_size, current.st_mtime_ns, current.st_ctime_ns)
                        != (before.st_size, before.st_mtime_ns, before.st_ctime_ns)):
                    raise ValueError("Source replaced during read")
            return data
    finally:
        os.close(fd)
