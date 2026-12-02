"""Multimodal K-line + Wyckoff Structure Overlay PNG Renderer for qcore-ai."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
from typing import Optional, Sequence

from qcore_contracts import GateEvidencePacket


@dataclass(frozen=True, slots=True)
class RenderedChart:
    symbol: str
    as_of_date: str
    png_path: Path
    png_sha256: str


class MultimodalChartRenderer:
    """Renders clean K-line + MA20 + Creek/Ice/Hard-Stop structure PNG for VLM ingestion."""

    def render_packet_chart(
        self,
        dates: Sequence[object],
        closes: Sequence[float],
        packet: GateEvidencePacket,
        output_png: Path | str,
        creek_t: Optional[float] = None,
        ice_l: Optional[float] = None,
    ) -> RenderedChart:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np

        out_p = Path(output_png)
        out_p.parent.mkdir(parents=True, exist_ok=True)

        y = np.asarray(closes, dtype=float)
        x = np.arange(len(y))
        fig, ax = plt.subplots(figsize=(9, 4.5), dpi=120)
        ax.plot(x, y, color="#1f77b4", linewidth=1.6, label="Close")

        if len(y) >= 20:
            ma20 = np.convolve(y, np.ones(20) / 20.0, mode="valid")
            ax.plot(x[19:], ma20, color="#ff7f0e", linewidth=1.2, linestyle="--", label="MA20")

        if creek_t is not None:
            ax.axhline(creek_t, color="#2ca02c", linestyle=":", linewidth=1.1, label=f"Creek/T={creek_t:.2f}")
        if ice_l is not None:
            ax.axhline(ice_l, color="#d62728", linestyle=":", linewidth=1.1, label=f"Ice/L={ice_l:.2f}")
        if packet.deterministic_gate_verdict.stop_loss_anchor is not None:
            sl = packet.deterministic_gate_verdict.stop_loss_anchor
            ax.axhline(sl, color="#9467bd", linestyle="-.", linewidth=1.1, label=f"HardStop={sl:.2f}")

        ax.set_title(
            f"{packet.symbol} | {packet.as_of_date} | Gate={packet.deterministic_gate_verdict.final_action} "
            f"(Score={packet.deterministic_gate_verdict.score:.1f})"
        )
        ax.grid(True, alpha=0.25)
        ax.legend(loc="best", fontsize=8)
        fig.tight_layout()
        fig.savefig(out_p, format="png")
        plt.close(fig)

        raw = out_p.read_bytes()
        return RenderedChart(
            symbol=packet.symbol,
            as_of_date=packet.as_of_date,
            png_path=out_p,
            png_sha256=hashlib.sha256(raw).hexdigest(),
        )
