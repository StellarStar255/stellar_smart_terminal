"""Single-use Unix PTY setup. Spawned with the slave on 0/1/2 and a status pipe on 3."""
import os
import sys


def launch(cwd, command):
    # Do not invoke the requested program unless this is a backend launch.
    try:
        import fcntl
        import stat
        import termios

        if not os.isatty(0) or not stat.S_ISFIFO(os.fstat(3).st_mode):
            os._exit(127)
        os.set_inheritable(3, False)
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        if cwd:
            os.chdir(cwd)
        env = os.environ
        if getattr(sys, 'frozen', False):
            # The helper's own bootloader injected its library paths again.
            from terminal_backend import scrub_packaging_env
            env = scrub_packaging_env(env.copy())
        # EOF alone could also mean that the interpreter failed to load.
        os.write(3, b'\0')
        os.execvpe(command[0], command, env)
    except BaseException as exc:
        try:
            os.write(3, str(exc).encode('utf-8', 'replace')[:1024] or b'PTY launch failed')
        finally:
            os._exit(127)


if __name__ == '__main__':
    launch(sys.argv[1], sys.argv[2:])
