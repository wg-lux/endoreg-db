use std::collections::{HashMap, HashSet};

use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

struct RegionBox {
    left: f64,
    top: f64,
    right: f64,
    bottom: f64,
    area: f64,
}

impl From<(f64, f64, f64, f64)> for RegionBox {
    fn from((x, y, width, height): (f64, f64, f64, f64)) -> Self {
        Self {
            left: x,
            top: y,
            right: x + width,
            bottom: y + height,
            area: width * height,
        }
    }
}

impl RegionBox {
    fn intersection_over_union(&self, human: &Self) -> f64 {
        // Ordered comparisons retain the first operand on ties and unordered values.
        let left = if human.left > self.left {
            human.left
        } else {
            self.left
        };
        let top = if human.top > self.top {
            human.top
        } else {
            self.top
        };
        let right = if human.right < self.right {
            human.right
        } else {
            self.right
        };
        let bottom = if human.bottom < self.bottom {
            human.bottom
        } else {
            self.bottom
        };
        if right <= left || bottom <= top {
            return 0.0;
        }
        let intersection = (right - left) * (bottom - top);
        let union = self.area + human.area - intersection;
        if union > 0.0 {
            intersection / union
        } else {
            0.0
        }
    }
}

type HumanRegion = (i128, i128, (f64, f64, f64, f64));

/// Count one-to-one region matches in proposal order, keeping the earliest tied human annotation.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn count_phi_region_matches(
    py: Python<'_>,
    proposals: Vec<(i128, (f64, f64, f64, f64))>,
    human_annotations: Vec<HumanRegion>,
    threshold: f64,
) -> usize {
    py.detach(move || {
        let mut humans_by_frame: HashMap<i128, Vec<(i128, RegionBox)>> = HashMap::new();
        for (frame_id, annotation_id, geometry) in human_annotations {
            humans_by_frame
                .entry(frame_id)
                .or_default()
                .push((annotation_id, geometry.into()));
        }

        let mut used = HashSet::new();
        for (frame_id, geometry) in proposals {
            let Some(humans) = humans_by_frame.get(&frame_id) else {
                continue;
            };
            let proposal = RegionBox::from(geometry);
            let mut best = None;
            let mut best_score = 0.0;
            for (annotation_id, human) in humans {
                if used.contains(annotation_id) {
                    continue;
                }
                let score = proposal.intersection_over_union(human);
                if score > best_score {
                    best_score = score;
                    best = Some(*annotation_id);
                }
            }
            if let Some(annotation_id) = best.filter(|_| best_score >= threshold) {
                used.insert(annotation_id);
            }
        }
        used.len()
    })
}

#[cfg(test)]
mod tests {
    use super::RegionBox;

    #[test]
    fn unordered_edges_keep_the_first_operand() {
        let finite = RegionBox::from((0.0, 0.0, 1.0, 1.0));
        let unordered = RegionBox::from((f64::NAN, 0.0, 1.0, 1.0));

        assert_eq!(finite.intersection_over_union(&unordered), 1.0);
        assert_eq!(unordered.intersection_over_union(&finite), 0.0);
    }
}
