"""The trained card finder's network (plan 21b section 6.2): a small centre-and-corners detector.

Licences: this file is Drop Rate's own code. The backbone is torchvision's MobileNetV3-Small
(BSD-3-Clause code; ImageNet weights published by torchvision under the same BSD-3-Clause licence).
No Ultralytics / YOLO code or weights are used (AGPL).

How it works (the CenterNet idea, written out here in a few lines):
  * input: an RGB frame resized to IN_W x IN_H (portrait, 9:16), ImageNet mean/std;
  * features at 1/16 scale: the backbone's stride-16 block plus its stride-32 end, upsampled
    (MobileNetV3-Small, chosen over -Large because this laptop trains it about 4x faster);
  * heads on that 14 x 24 grid:
      heat  (3 channels, sigmoid): how likely a card_front / card_back / slab centre is in each cell;
      quad  (8 channels): the four corners (TL, TR, BR, BL) as offsets from the cell centre, in
            units of QUAD_UNIT input pixels.
  * decoding keeps the cells that are local maxima of heat above a threshold.

The decode is also written in numpy (engine/finder_net_onnx.py), so the service needs only
onnxruntime, not torch.
"""
from __future__ import annotations

import torch
from torch import nn
import torch.nn.functional as F

IN_W, IN_H = 224, 384
STRIDE = 16
GRID_W, GRID_H = IN_W // STRIDE, IN_H // STRIDE
CLASSES = ("card_front", "card_back", "slab")
QUAD_UNIT = 64.0
MEAN = (0.485, 0.456, 0.406)
STD = (0.229, 0.224, 0.225)


class FinderNet(nn.Module):
    def __init__(self, pretrained: bool = True):
        super().__init__()
        from torchvision.models import mobilenet_v3_small, MobileNet_V3_Small_Weights

        net = mobilenet_v3_small(weights=MobileNet_V3_Small_Weights.IMAGENET1K_V1 if pretrained else None)
        feats = net.features
        self.to16 = feats[:9]         # ... stride 16, 48 channels
        self.to32 = feats[9:]         # ... stride 32, 576 channels
        self.reduce32 = nn.Sequential(nn.Conv2d(576, 96, 1, bias=False), nn.BatchNorm2d(96), nn.ReLU(inplace=True))
        self.mix = nn.Sequential(
            nn.Conv2d(48 + 96, 96, 3, padding=1, bias=False), nn.BatchNorm2d(96), nn.ReLU(inplace=True),
            nn.Conv2d(96, 96, 3, padding=1, bias=False), nn.BatchNorm2d(96), nn.ReLU(inplace=True))
        self.heat = nn.Conv2d(96, len(CLASSES), 1)
        self.quad = nn.Conv2d(96, 8, 1)
        nn.init.constant_(self.heat.bias, -2.2)     # start near "no card" (focal-loss prior)

    def forward(self, x: torch.Tensor):
        f16 = self.to16(x)
        f32 = self.reduce32(self.to32(f16))
        f32 = F.interpolate(f32, size=f16.shape[-2:], mode="nearest")
        h = self.mix(torch.cat([f16, f32], 1))
        return torch.sigmoid(self.heat(h)), self.quad(h)


def focal_loss(pred: torch.Tensor, target: torch.Tensor, alpha: float = 2.0, beta: float = 4.0) -> torch.Tensor:
    """CenterNet's penalty-reduced focal loss; target is a Gaussian heat map with 1 at each centre."""
    pred = pred.clamp(1e-4, 1 - 1e-4)
    pos = target.eq(1).float()
    neg = 1 - pos
    pos_loss = torch.log(pred) * (1 - pred) ** alpha * pos
    neg_loss = torch.log(1 - pred) * pred ** alpha * (1 - target) ** beta * neg
    n = pos.sum().clamp(min=1)
    return -(pos_loss.sum() + neg_loss.sum()) / n
