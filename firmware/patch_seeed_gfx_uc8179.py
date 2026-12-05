Import("env")

from pathlib import Path
import re

pioenv = env.subst("$PIOENV")
if pioenv in ("trmnl_og", "trmnl_diag"):
    libdeps = Path(env.subst("$PROJECT_LIBDEPS_DIR")) / pioenv / "Seeed_GFX"
    target = libdeps / "TFT_Drivers" / "UC8179_Defines.h"
    if not target.is_file():
        raise RuntimeError("Seeed_GFX UC8179 driver was not installed at " + str(target))

    source = target.read_text(encoding="utf-8")
    if "seeedGfxBusyTimedOut" in source:
        print("Seeed_GFX UC8179 BUSY timeout patch already present")
    else:
        pattern = re.compile(
            r"#ifdef TFT_BUSY\s+#define CHECK_BUSY\(\).*?#else\s+#define CHECK_BUSY\(\)\s+#endif",
            re.S,
        )
        replacement = r"""#ifdef TFT_BUSY
#define CHECK_BUSY() \
    do \
    { \
        if (seeedGfxBusyTimedOut) break; \
        const uint32_t busy_started = millis(); \
        while (!digitalRead(TFT_BUSY)) \
        { \
            if ((millis() - busy_started) >= 15000) \
            { \
                seeedGfxBusyTimedOut = true; \
                break; \
            } \
            delay(10); \
        } \
    } while (0)
#else
#define CHECK_BUSY()
#endif"""
        updated, count = pattern.subn(lambda _match: replacement, source, count=1)
        if count != 1:
            raise RuntimeError("Could not find the expected Seeed_GFX UC8179 CHECK_BUSY macro")
        target.write_text(updated, encoding="utf-8", newline="\n")
        print("Applied bounded UC8179 BUSY wait (15 s) for TRMNL")
