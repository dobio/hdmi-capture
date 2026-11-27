# 测试用的辅助程序。Python 单元测试会在需要时自动调用 make。
#
#   make rgacsc_dmabuf        rgacsc 的 dma-buf 输入测试
#   make yuvrange_test        yuvrange 的数值测试
CFLAGS ?= -O2 -Wall
PKGS = gstreamer-1.0 gstreamer-app-1.0 gstreamer-video-1.0 gstreamer-allocators-1.0
PLUGINS_DIR := $(abspath ../gst-plugins)
LDLIBS = $(shell pkg-config --libs $(PKGS)) -lm

all: rgacsc_dmabuf yuvrange_test

rgacsc_dmabuf: rgacsc_dmabuf.c
	$(CC) $(CFLAGS) -DPLUGINS_DIR='"$(PLUGINS_DIR)"' -o $@ $< $(shell pkg-config --cflags $(PKGS)) $(LDLIBS)

yuvrange_test: yuvrange_test.c
	$(CC) $(CFLAGS) -DPLUGINS_DIR='"$(PLUGINS_DIR)"' -o $@ $< $(shell pkg-config --cflags $(PKGS)) $(LDLIBS)

clean:
	rm -f rgacsc_dmabuf yuvrange_test

.PHONY: all clean
