import unittest
import numpy as np
import pandas as pd
from qcore_analytics.panel_tensor import ContiguousPanelTensor
from qcore_factors.cross_section import CrossSectionNormalizer


class TestV294StageBScaleUpgrades(unittest.TestCase):
    def test_fwl_native_2d_pit_industry_matrix(self):
        rng = np.random.default_rng(42)
        t, n = 20, 30
        dates = [f"2025-01-{i+1:02d}" for i in range(t)]
        syms = [f"6000{j:02d}.SH" for j in range(n)]
        fac = pd.DataFrame(rng.normal(size=(t, n)), index=dates, columns=syms)
        sz = pd.DataFrame(rng.normal(10.0, 1.0, size=(t, n)), index=dates, columns=syms)
        # Time-varying PIT industry switches at day 10
        ind_arr = np.tile(np.array(["A", "B", "C"] * 10), (t, 1))
        ind_arr[10:, 0] = "C"
        ind_df = pd.DataFrame(ind_arr, index=dates, columns=syms)
        out = CrossSectionNormalizer().normalize_panel_fwl(fac, industry=ind_df, log_mcap=sz)
        self.assertEqual(out.shape, (t, n))
        # Each industry group must be zero-mean per day
        for grp in ("A", "B", "C"):
            m = ind_arr[15] == grp
            self.assertAlmostEqual(float(np.nanmean(out.iloc[15].to_numpy()[m])), 0.0, places=5)

    def test_panel_tensor_to_float32_halves_memory(self):
        t, n = 50, 40
        a = np.ones((t, n), dtype=np.float64)
        p64 = ContiguousPanelTensor(
            dates=tuple(str(i) for i in range(t)), symbols=tuple(str(j) for j in range(n)),
            open=a, high=a, low=a, close=a, volume=a, amount=a, valid_mask=np.ones((t, n), dtype=bool),
        )
        p32 = p64.to_float32()
        self.assertLess(p32.memory_bytes, p64.memory_bytes * 0.55)
        self.assertEqual(p32.close.dtype, np.float32)


if __name__ == "__main__":
    unittest.main()
