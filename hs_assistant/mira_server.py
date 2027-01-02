"""Starts HearthMagician's inference server with the attention kernels that work.

AMD's Windows build of torch (2.12.0+rocm7.14.1, RX 9070 XT) fails in the fused
scaled_dot_product_attention kernels with "CUDA error: invalid argument". The
plain one is correct, and fast enough for a model this small.

    python mira_server.py path/to/autostone_gpu_server.py <its arguments>
"""

import runpy
import sys
from pathlib import Path


def plain_attention():
    import torch
    torch.backends.cuda.enable_flash_sdp(False)
    torch.backends.cuda.enable_mem_efficient_sdp(False)
    torch.backends.cuda.enable_math_sdp(True)


if __name__ == "__main__":
    sys.argv = sys.argv[1:]
    sys.path[0] = str(Path(sys.argv[0]).parent)
    plain_attention()
    runpy.run_path(sys.argv[0], run_name="__main__")
