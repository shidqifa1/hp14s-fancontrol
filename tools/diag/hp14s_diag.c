// SPDX-License-Identifier: GPL-2.0
/*
 * hp14s_diag - read/write diagnostic helper for HP 14s-dk1xxx fan RE.
 *
 * Exposes:
 *   /dev/hp14s_ec    256-byte EC RAM window via ACPI ec_read()/ec_write()
 *   /dev/hp14s_h2rm  256-byte H2RM shared-memory window (0xFE700600)
 *   /sys/kernel/hp14s_diag/wmi         raw HP BIOS WMI query trigger
 *   /sys/kernel/hp14s_diag/wmi_result  result of last query
 *
 * WMI attribute input format (space separated):
 *   <command_u32> <query_u32> <insize> <outsize> [hex-data]
 * e.g.:
 *   echo "0x20008 0x11 1 4 00" > /sys/kernel/hp14s_diag/wmi
 *   echo "0x20008 0x27 4 0 01000000" > /sys/kernel/hp14s_diag/wmi
 */

#include <linux/acpi.h>
#include <linux/capability.h>
#include <linux/fs.h>
#include <linux/init.h>
#include <linux/io.h>
#include <linux/kernel.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/sysfs.h>
#include <linux/uaccess.h>
#include <linux/kobject.h>

#define H2RM_PHYS 0xFE700600UL
#define H2RM_LEN  0x100
#define HPWMI_BIOS_GUID "5FB7F034-2C63-45E9-BE91-3D44E2C707E4"

struct bios_args_diag {
	u32 signature;
	u32 command;
	u32 commandtype;
	u32 datasize;
	u8 data[];
};

struct bios_return_diag {
	u32 sigpass;
	u32 return_code;
};

static void __iomem *h2rm_map;
static DEFINE_MUTEX(diag_lock);
static bool allow_h2rm_write;
module_param(allow_h2rm_write, bool, 0600);
MODULE_PARM_DESC(allow_h2rm_write, "Allow writes to H2RM shared memory window");

static char wmi_result_buf[1024];

/* ------------------------- /dev/hp14s_ec ------------------------- */

static ssize_t hp14s_ec_read(struct file *f, char __user *buf, size_t count,
			     loff_t *ppos)
{
	u8 tmp[64];
	size_t done = 0;
	unsigned long addr = *ppos;

	if (addr >= 256)
		return 0;
	if (count > 256 - addr)
		count = 256 - addr;

	while (done < count) {
		size_t chunk = min_t(size_t, count - done, sizeof(tmp));
		size_t i;

		for (i = 0; i < chunk; i++) {
			u8 val = 0;
			u8 a = (u8)(addr + done + i);
			int ret = ec_read(a, &val);

			if (ret)
				return done ? done : -EIO;
			tmp[i] = val;
		}
		if (copy_to_user(buf + done, tmp, chunk))
			return -EFAULT;
		done += chunk;
	}
	*ppos += done;
	return done;
}

static ssize_t hp14s_ec_write(struct file *f, const char __user *buf,
			      size_t count, loff_t *ppos)
{
	u8 tmp[64];
	size_t done = 0;
	unsigned long addr = *ppos;

	if (!capable(CAP_SYS_RAWIO))
		return -EPERM;
	if (addr >= 256)
		return 0;
	if (count > 256 - addr)
		count = 256 - addr;

	while (done < count) {
		size_t chunk = min_t(size_t, count - done, sizeof(tmp));
		size_t i;

		if (copy_from_user(tmp, buf + done, chunk))
			return -EFAULT;
		for (i = 0; i < chunk; i++) {
			u8 a = (u8)(addr + done + i);
			int ret = ec_write(a, tmp[i]);

			if (ret)
				return done ? done : -EIO;
		}
		done += chunk;
	}
	*ppos += done;
	return done;
}

static loff_t hp14s_ec_llseek(struct file *f, loff_t off, int whence)
{
	if (whence == SEEK_SET && off >= 0 && off <= 256)
		f->f_pos = off;
	else
		return -EINVAL;
	return f->f_pos;
}

static const struct file_operations hp14s_ec_fops = {
	.owner = THIS_MODULE,
	.read = hp14s_ec_read,
	.write = hp14s_ec_write,
	.llseek = hp14s_ec_llseek,
};

static struct miscdevice hp14s_ec_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "hp14s_ec",
	.fops = &hp14s_ec_fops,
	.mode = 0600,
};

/* ------------------------ /dev/hp14s_h2rm ------------------------ */

static ssize_t hp14s_h2rm_read(struct file *f, char __user *buf, size_t count,
			       loff_t *ppos)
{
	u8 tmp[64];
	size_t done = 0;
	unsigned long addr = *ppos;

	if (!h2rm_map)
		return -ENODEV;
	if (addr >= H2RM_LEN)
		return 0;
	if (count > H2RM_LEN - addr)
		count = H2RM_LEN - addr;

	while (done < count) {
		size_t chunk = min_t(size_t, count - done, sizeof(tmp));
		size_t i;

		for (i = 0; i < chunk; i++)
			tmp[i] = ioread8(h2rm_map + addr + done + i);
		if (copy_to_user(buf + done, tmp, chunk))
			return -EFAULT;
		done += chunk;
	}
	*ppos += done;
	return done;
}

static ssize_t hp14s_h2rm_write(struct file *f, const char __user *buf,
				size_t count, loff_t *ppos)
{
	u8 tmp[64];
	size_t done = 0;
	unsigned long addr = *ppos;

	if (!h2rm_map)
		return -ENODEV;
	if (!allow_h2rm_write)
		return -EPERM;
	if (!capable(CAP_SYS_RAWIO))
		return -EPERM;
	if (addr >= H2RM_LEN)
		return 0;
	if (count > H2RM_LEN - addr)
		count = H2RM_LEN - addr;

	while (done < count) {
		size_t chunk = min_t(size_t, count - done, sizeof(tmp));
		size_t i;

		if (copy_from_user(tmp, buf + done, chunk))
			return -EFAULT;
		for (i = 0; i < chunk; i++)
			iowrite8(tmp[i], h2rm_map + addr + done + i);
		done += chunk;
	}
	*ppos += done;
	return done;
}

static loff_t hp14s_h2rm_llseek(struct file *f, loff_t off, int whence)
{
	if (whence == SEEK_SET && off >= 0 && off <= H2RM_LEN)
		f->f_pos = off;
	else
		return -EINVAL;
	return f->f_pos;
}

static const struct file_operations hp14s_h2rm_fops = {
	.owner = THIS_MODULE,
	.read = hp14s_h2rm_read,
	.write = hp14s_h2rm_write,
	.llseek = hp14s_h2rm_llseek,
};

static struct miscdevice hp14s_h2rm_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "hp14s_h2rm",
	.fops = &hp14s_h2rm_fops,
	.mode = 0600,
};

/* --------------------------- WMI raw ---------------------------- */

static int encode_outsize_for_pvsz(int outsize)
{
	if (outsize > 4096)
		return -EINVAL;
	if (outsize > 1024)
		return 5;
	if (outsize > 128)
		return 4;
	if (outsize > 4)
		return 3;
	if (outsize > 0)
		return 2;
	return 1;
}

static int hexval(char c)
{
	if (c >= '0' && c <= '9')
		return c - '0';
	if (c >= 'a' && c <= 'f')
		return c - 'a' + 10;
	if (c >= 'A' && c <= 'F')
		return c - 'A' + 10;
	return -1;
}

static int parse_hex_to_buf(const char *hex, u8 *buf, int maxlen)
{
	int n = 0;
	int hi = -1;

	while (*hex && *hex != '\n' && *hex != ' ') {
		int v = hexval(*hex++);

		if (v < 0)
			return -EINVAL;
		if (hi < 0) {
			hi = v;
		} else {
			if (n >= maxlen)
				return -E2BIG;
			buf[n++] = (u8)((hi << 4) | v);
			hi = -1;
		}
	}
	if (hi >= 0)
		return -EINVAL;
	return n;
}

static ssize_t wmi_store(struct kobject *kobj, struct kobj_attribute *attr,
			 const char *buf, size_t count)
{
	unsigned int command, query;
	int insize, outsize;
	char hex[300] = "";
	int mid, actual_insize;
	struct bios_args_diag *args;
	struct acpi_buffer input, output = { ACPI_ALLOCATE_BUFFER, NULL };
	union acpi_object *obj;
	struct bios_return_diag *ret;
	acpi_status status;
	int i, pos;

	if (sscanf(buf, "%i %i %d %d %255s", &command, &query, &insize,
		   &outsize, hex) < 4)
		return -EINVAL;
	if (insize < 0 || insize > 128 || outsize < 0 || outsize > 4096)
		return -EINVAL;

	mutex_lock(&diag_lock);

	mid = encode_outsize_for_pvsz(outsize);
	if (mid < 0) {
		mutex_unlock(&diag_lock);
		return mid;
	}

	actual_insize = max(insize, 128);
	args = kzalloc(sizeof(*args) + actual_insize, GFP_KERNEL);
	if (!args) {
		mutex_unlock(&diag_lock);
		return -ENOMEM;
	}

	args->signature = 0x55434553;
	args->command = command;
	args->commandtype = query;
	args->datasize = insize;

	if (hex[0]) {
		int n = parse_hex_to_buf(hex, args->data, insize);

		if (n < 0) {
			kfree(args);
			mutex_unlock(&diag_lock);
			return n;
		}
	}

	input.length = sizeof(*args) + actual_insize;
	input.pointer = args;

	status = wmi_evaluate_method(HPWMI_BIOS_GUID, 0, mid, &input, &output);
	if (ACPI_FAILURE(status)) {
		pos = scnprintf(wmi_result_buf, sizeof(wmi_result_buf),
				"acpi_status=0x%x cmd=0x%x query=0x%x",
				(unsigned int)status, command, query);
		goto out;
	}

	obj = output.pointer;
	if (!obj || obj->type != ACPI_TYPE_BUFFER ||
	    obj->buffer.length < sizeof(*ret)) {
		pos = scnprintf(wmi_result_buf, sizeof(wmi_result_buf),
				"bad_output type=%d len=%u",
				obj ? obj->type : -1,
				obj ? obj->buffer.length : 0);
		goto out;
	}

	ret = (struct bios_return_diag *)obj->buffer.pointer;
	pos = scnprintf(wmi_result_buf, sizeof(wmi_result_buf),
			"acpi_status=0 bios_ret=0x%x sigpass=0x%x out=%zu data=",
			ret->return_code, ret->sigpass,
			obj->buffer.length - sizeof(*ret));
	for (i = sizeof(*ret);
	     i < obj->buffer.length && pos < (int)sizeof(wmi_result_buf) - 4;
	     i++) {
		u8 b = obj->buffer.pointer[i];

		pos += scnprintf(wmi_result_buf + pos,
				 sizeof(wmi_result_buf) - pos, "%02x", b);
	}
	pos += scnprintf(wmi_result_buf + pos,
			 sizeof(wmi_result_buf) - pos, "\n");

out:
	if (output.pointer)
		kfree(output.pointer);
	kfree(args);
	mutex_unlock(&diag_lock);
	return count;
}

static ssize_t wmi_result_show(struct kobject *kobj,
			       struct kobj_attribute *attr, char *buf)
{
	ssize_t ret;

	mutex_lock(&diag_lock);
	ret = scnprintf(buf, 1024, "%s", wmi_result_buf);
	mutex_unlock(&diag_lock);
	return ret;
}

static struct kobj_attribute wmi_attr = __ATTR(wmi, 0200, NULL, wmi_store);
static struct kobj_attribute wmi_result_attr =
	__ATTR(wmi_result, 0444, wmi_result_show, NULL);

static struct attribute *diag_attrs[] = {
	&wmi_attr.attr,
	&wmi_result_attr.attr,
	NULL,
};

static const struct attribute_group diag_group = {
	.attrs = diag_attrs,
};

static struct kobject *diag_kobj;

/* ------------------------------ init ----------------------------- */

static int __init hp14s_diag_init(void)
{
	int ret;

	ret = misc_register(&hp14s_ec_dev);
	if (ret)
		return ret;

	ret = misc_register(&hp14s_h2rm_dev);
	if (ret) {
		misc_deregister(&hp14s_ec_dev);
		return ret;
	}

	h2rm_map = ioremap(H2RM_PHYS, H2RM_LEN);
	if (!h2rm_map)
		pr_warn("hp14s_diag: ioremap(0x%lx) failed\n", H2RM_PHYS);

	diag_kobj = kobject_create_and_add("hp14s_diag", kernel_kobj);
	if (!diag_kobj) {
		ret = -ENOMEM;
		goto err_h2rm;
	}
	ret = sysfs_create_group(diag_kobj, &diag_group);
	if (ret)
		goto err_kobj;

	pr_info("hp14s_diag: loaded (ec, h2rm, wmi)\n");
	return 0;

err_kobj:
	kobject_put(diag_kobj);
err_h2rm:
	if (h2rm_map)
		iounmap(h2rm_map);
	misc_deregister(&hp14s_h2rm_dev);
	misc_deregister(&hp14s_ec_dev);
	return ret;
}

static void __exit hp14s_diag_exit(void)
{
	if (diag_kobj) {
		sysfs_remove_group(diag_kobj, &diag_group);
		kobject_put(diag_kobj);
	}
	if (h2rm_map)
		iounmap(h2rm_map);
	misc_deregister(&hp14s_h2rm_dev);
	misc_deregister(&hp14s_ec_dev);
	pr_info("hp14s_diag: unloaded\n");
}

module_init(hp14s_diag_init);
module_exit(hp14s_diag_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("HP 14s fan reverse-engineering diagnostic helper");
MODULE_AUTHOR("hp14s-fancontrol");
