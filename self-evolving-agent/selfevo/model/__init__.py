"""架构基因组与权重移植。"""

from selfevo.model.genome import Genome, random_genome
from selfevo.model.transplant import build_model, transplant_weights

__all__ = ["Genome", "random_genome", "build_model", "transplant_weights"]
