# 编译 libgstcolorfix.so。Python 工具会从本目录加载它，不往系统里装任何东西：
#   make            编译
#   make clean      删除编译产物
CXX ?= g++
CXXFLAGS ?= -O2 -Wall
PKGS = gstreamer-1.0 gstreamer-base-1.0 gstreamer-video-1.0 gstreamer-allocators-1.0 librga
SOURCES = gstcolorfix.cpp gstcolorfix_rgacsc.cpp gstyuvrange.cpp gstnv24align.cpp

all: libgstcolorfix.so

libgstcolorfix.so: $(SOURCES) gstcolorfix.h gstyuvrange.h gstcolorfix_rgacsc.h gstnv24align.h
	$(CXX) $(CXXFLAGS) -shared -fPIC -o $@ $(SOURCES) $(shell pkg-config --cflags --libs $(PKGS))

clean:
	rm -f libgstcolorfix.so

.PHONY: all clean
