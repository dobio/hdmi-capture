# Build the GStreamer 1.26 v4l2 plugin with the NV24 fix for this project.
SOURCE = gst-plugins-good-1.26.10
URL = https://gstreamer.freedesktop.org/src/gst-plugins-good/$(SOURCE).tar.xz
SHA256 = 7beacb5daba3c6751ebc1c85017d9b1d6de64e24798125932c73c8b1dbeb3bc9

.PHONY: all
all: libgstvideo4linux2.so

libgstvideo4linux2.so: nv24-contiguous.patch Makefile
	@set -eu; \
	work=$$(mktemp -d .build.XXXXXXXX); \
	trap 'rm -rf "$$work"' EXIT; \
	curl -fsSL "$(URL)" -o "$$work/source.tar.xz"; \
	printf '%s  %s\n' "$(SHA256)" "$$work/source.tar.xz" | sha256sum -c -; \
	tar -xf "$$work/source.tar.xz" -C "$$work"; \
	patch -d "$$work/$(SOURCE)" -p1 < "$<"; \
	meson setup "$$work/build" "$$work/$(SOURCE)" --wrap-mode=nodownload \
		-Dbuildtype=release -Dauto_features=disabled -Dtests=disabled -Dexamples=disabled \
		-Dv4l2=enabled -Dv4l2-gudev=enabled -Dv4l2-libv4l2=enabled; \
	meson compile -C "$$work/build" gstvideo4linux2; \
	mv "$$work/build/sys/v4l2/$@" "$@"
