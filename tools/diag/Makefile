obj-m += hp14s_diag.o

KDIR ?= /usr/src/linux-headers-7.0.0-48-generic
PWD  := $(shell pwd)

all:
	$(MAKE) -C $(KDIR) M=$(PWD) modules

clean:
	$(MAKE) -C $(KDIR) M=$(PWD) clean
