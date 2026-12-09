#pragma once

#include <stdint.h>

// Keep firmware identity in one place so the host build manifest and board
// status report the same SemVer, OTA protocol, partition layout, and slot size.
#define PAPER_AGENT_FIRMWARE_REVISION "1.6.3"
#define PAPER_AGENT_OTA_PROTOCOL 1
#define PAPER_AGENT_LAYOUT_ID "paper-8mb-dual-v1"
#define PAPER_AGENT_APP_CAPACITY_BYTES 0x330000
