// SPDX-License-Identifier: GPL-2.0-only
/*
 * Minisforum MS-03 / PTWSA read-only IT5571 hardware monitor.
 * Derived from ltdstudio/minisforum-n5-it5571 and SirRenix's downstream
 * work via shenlijun/minisforum-it5571-fan-proxmox (ms03.2).
 * Modified 2026-12-23: PTWSA only, no control paths or raw primary EC I/O.
 * Channel assignments on this firmware still require physical verification.
 */
#include <linux/acpi.h>
#include <linux/delay.h>
#include <linux/dmi.h>
#include <linux/hwmon.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/ioport.h>
#include <linux/jiffies.h>
#include <linux/ktime.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/platform_device.h>
#include <linux/slab.h>

#define DRV_NAME "ms03_it5571"
#define PMC_DATA 0x68
#define PMC_CMD  0x6c
#define PMC_READ 0xd5
#define OBF BIT(0)
#define IBF BIT(1)

static const struct dmi_system_id boards[] = {
	{
		.ident = "Minisforum MS-03 / PTWSA",
		.matches = {
			DMI_EXACT_MATCH(DMI_SYS_VENDOR, "Micro Computer (HK) Tech Limited"),
			DMI_EXACT_MATCH(DMI_PRODUCT_NAME, "MS-03"),
			DMI_EXACT_MATCH(DMI_BOARD_NAME, "PTWSA"),
		},
	},
	{}
};
MODULE_DEVICE_TABLE(dmi, boards);

static bool ms03_ec_temps = true;
module_param(ms03_ec_temps, bool, 0444);
MODULE_PARM_DESC(ms03_ec_temps, "Expose temperature inputs via the ACPI EC");

static const u8 offsets[] = { 0x09, 0x04, 0x05, 0x06 };
static const char * const temp_labels[] = {
	"EC 0x09", "EC 0x04", "EC 0x05", "EC 0x06"
};
static const char * const fan_labels[] = {
	"PTWSA TACH1", "PTWSA TACH2", "PTWSA TACH3"
};
static const u8 tach_low[] = { 0x18, 0x16, 0x14 };

struct sample {
	unsigned long updated;
	bool valid;
	long value;
	int err;
};

struct ms03 {
	struct device *dev;
	struct mutex lock;
	bool temps;
	bool resync;
	ktime_t deadline;
	struct sample fan[ARRAY_SIZE(tach_low)];
	struct sample temp[ARRAY_SIZE(offsets)];
};

/* The whole high/low/high sequence shares a one-second poll budget. */
static int wait_status(struct ms03 *data, u8 mask, bool set)
{
	s64 left = ktime_us_delta(data->deadline, ktime_get());
	u8 status;
	int ret = -ETIMEDOUT;

	if (left > 0)
		ret = read_poll_timeout(inb, status, !!(status & mask) == set,
					50, min_t(s64, left, 100000), false, PMC_CMD);
	if (ret) {
		data->resync = true;
		dev_warn_ratelimited(data->dev, "PMC2 read timed out\n");
	}
	return ret;
}

/* Only tachometer read commands reach PMC2. No fan mode or duty writes. */
static int tach_byte(struct ms03 *data, u8 reg, u8 *value)
{
	int i, ret;

	if (data->resync) {
		usleep_range(10000, 20000);
		data->resync = false;
	}
	for (i = 0; i < 16 && (inb(PMC_CMD) & OBF); i++)
		(void)inb(PMC_DATA);
	if (inb(PMC_CMD) & OBF) {
		data->resync = true;
		return -EIO;
	}
	ret = wait_status(data, IBF, false);
	if (ret)
		return ret;
	outb(PMC_READ, PMC_CMD);
	ret = wait_status(data, IBF, false);
	if (ret)
		return ret;
	outb(reg, PMC_DATA);
	ret = wait_status(data, IBF, false);
	if (ret)
		return ret;
	ret = wait_status(data, OBF, true);
	if (!ret)
		*value = inb(PMC_DATA);
	return ret;
}

static int read_rpm(struct ms03 *data, int channel, long *value)
{
	u8 reg = tach_low[channel], before, after, low;
	int i, ret;

	data->deadline = ktime_add_ms(ktime_get(), 1000);
	for (i = 0; i < 4; i++) {
		ret = tach_byte(data, reg + 1, &before);
		if (ret)
			return ret;
		ret = tach_byte(data, reg, &low);
		if (ret)
			return ret;
		ret = tach_byte(data, reg + 1, &after);
		if (ret)
			return ret;
		if (before == after) {
			*value = ((long)before << 8) | low;
			return *value == 0xffff ? -ENODATA : 0;
		}
	}
	return -EAGAIN;
}

static int read_temp(int channel, long *value)
{
#ifdef CONFIG_ACPI
	u8 raw;
	int ret = ec_read(offsets[channel], &raw);

	if (ret)
		return ret;
	if (!raw || raw == 0xff)
		return -ENODATA;
	*value = (long)(s8)raw * 1000;
	return 0;
#else
	return -EOPNOTSUPP;
#endif
}

static umode_t visible(const void *priv, enum hwmon_sensor_types type,
		       u32 attr, int channel)
{
	const struct ms03 *data = priv;

	if (channel < 0)
		return 0;
	if (type == hwmon_fan && channel < ARRAY_SIZE(tach_low) &&
	    (attr == hwmon_fan_input || attr == hwmon_fan_label))
		return 0444;
	if (type == hwmon_temp && data->temps && channel < ARRAY_SIZE(offsets) &&
	    (attr == hwmon_temp_input || attr == hwmon_temp_label))
		return 0444;
	return 0;
}

static int ms03_read(struct device *dev, enum hwmon_sensor_types type,
		     u32 attr, int channel, long *value)
{
	struct ms03 *data = dev_get_drvdata(dev);
	struct sample *s;
	int ret;

	if (!visible(data, type, attr, channel))
		return -EOPNOTSUPP;
	if (type == hwmon_fan && attr == hwmon_fan_input)
		s = &data->fan[channel];
	else if (type == hwmon_temp && attr == hwmon_temp_input)
		s = &data->temp[channel];
	else
		return -EOPNOTSUPP;

	if (mutex_lock_killable(&data->lock))
		return -EINTR;
	/* Cache errors too, so polling a missing channel cannot flood the EC. */
	if (!s->valid || time_after_eq(jiffies, s->updated + HZ)) {
		s->err = type == hwmon_fan ? read_rpm(data, channel, &s->value) :
					     read_temp(channel, &s->value);
		s->updated = jiffies;
		s->valid = true;
	}
	ret = s->err;
	if (!ret)
		*value = s->value;
	mutex_unlock(&data->lock);
	return ret;
}

static int ms03_label(struct device *dev, enum hwmon_sensor_types type,
		      u32 attr, int channel, const char **label)
{
	if (!visible(dev_get_drvdata(dev), type, attr, channel))
		return -EOPNOTSUPP;
	if (type == hwmon_fan && attr == hwmon_fan_label)
		*label = fan_labels[channel];
	else if (type == hwmon_temp && attr == hwmon_temp_label)
		*label = temp_labels[channel];
	else
		return -EOPNOTSUPP;
	return 0;
}

static const struct hwmon_ops ops = {
	.is_visible = visible,
	.read = ms03_read,
	.read_string = ms03_label,
};

#define T_CH (HWMON_T_INPUT | HWMON_T_LABEL)
#define F_CH (HWMON_F_INPUT | HWMON_F_LABEL)
static const struct hwmon_channel_info *channels[] = {
	HWMON_CHANNEL_INFO(temp, T_CH, T_CH, T_CH, T_CH),
	HWMON_CHANNEL_INFO(fan, F_CH, F_CH, F_CH),
	NULL
};

static const struct hwmon_chip_info chip = {
	.ops = &ops,
	.info = channels,
};

static int __init ms03_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev, *hwmon;
	struct ms03 *data;

	if (!devm_request_region(dev, PMC_DATA, 1, DRV_NAME) ||
	    !devm_request_region(dev, PMC_CMD, 1, DRV_NAME))
		return dev_err_probe(dev, -EBUSY, "PMC2 ports already in use\n");
	data = devm_kzalloc(dev, sizeof(*data), GFP_KERNEL);
	if (!data)
		return -ENOMEM;
	data->dev = dev;
	mutex_init(&data->lock);
#ifdef CONFIG_ACPI
	data->temps = ms03_ec_temps && ec_get_handle();
#endif
	hwmon = devm_hwmon_device_register_with_info(dev, DRV_NAME, data, &chip, NULL);
	if (IS_ERR(hwmon))
		return PTR_ERR(hwmon);
	dev_info(dev, "MS-03 / PTWSA read-only, ACPI EC temperatures %s\n",
		 data->temps ? "enabled" : "unavailable or disabled");
	return 0;
}

static struct platform_driver driver = {
	.driver = { .name = DRV_NAME },
};
static struct platform_device *pdev;

static int __init ms03_init(void)
{
	if (!dmi_check_system(boards))
		return -ENODEV;
	pdev = platform_create_bundle(&driver, ms03_probe, NULL, 0, NULL, 0);
	return PTR_ERR_OR_ZERO(pdev);
}

static void __exit ms03_exit(void)
{
	platform_device_unregister(pdev);
	platform_driver_unregister(&driver);
}

module_init(ms03_init);
module_exit(ms03_exit);
MODULE_AUTHOR("ltdstudio, SirRenix and shenlijun");
MODULE_DESCRIPTION("Minisforum MS-03 PTWSA IT5571 read-only sensors");
MODULE_LICENSE("GPL");
MODULE_VERSION("0.1.0");
