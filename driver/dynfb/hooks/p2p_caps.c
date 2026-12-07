
    //
    // cmpunlocker --p2p: override the GSP restriction on the cards this driver
    // unlocks, and on those cards only: the two CMP SKUs and a CMP carrying an
    // A100 VBIOS, which answers to 0x20B5 and has the same P2P block held shut by
    // the same fuses. A capability report is not a substitute for testing real
    // transfers.
    //
    {
        NvU32 cmpDevId = pGpu->idInfo.PCIDeviceID >> 16;
        if (cmpDevId == 0x20C2 || cmpDevId == 0x2082 || cmpDevId == 0x20B5)
        {
            pGpu->pcieP2PReadCaps = 0;  // NV0000_P2P_CAPS_STATUS_OK
            pGpu->pcieP2PWriteCaps = 0; // NV0000_P2P_CAPS_STATUS_OK
            NV_PRINTF(LEVEL_ERROR,
                      "CMPUNLOCK: PCIe P2P caps forced to OK (--p2p)\n");
        }
    }
