use pyo3::prelude::*;
use pyo3_stub_gen::derive::gen_stub_pyfunction;

type Bounds = (Option<f64>, Option<f64>);
type Bands = (Bounds, Option<Bounds>, Option<Bounds>, Option<Bounds>);

/// Resolve the two normal bounds independently and return warnings in model order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn resolve_lab_normal_range(
    lab_value_name: &str,
    age: &str,
    gender_name: &str,
    flags: (bool, bool, bool),
    bands: Bands,
) -> (Bounds, Vec<String>) {
    let (gender_dependent, age_dependent, special_case) = flags;
    let (general, male, female, other) = bands;
    let mut warnings = Vec::new();
    let mut context = Vec::new();
    let mut bounds = general;

    if gender_dependent {
        let (lookup, band) = match gender_name {
            "male" => ("male", male),
            "female" => ("female", female),
            "other" => ("other", other),
            "" => {
                warnings.push(format!(
                    "Gender not provided for gender-dependent LabValue '{lab_value_name}'. Defaulting to 'male' range."
                ));
                ("male", male)
            }
            _ => {
                warnings.push(format!(
                    "Normal range for gender '{gender_name}' not found for LabValue '{lab_value_name}'. Defaulting to 'male' range."
                ));
                ("male", male)
            }
        };
        if let Some((minimum, maximum)) = band {
            bounds = (minimum.or(general.0), maximum.or(general.1));
        } else {
            warnings.push(format!(
                "No gender-specific data found for '{lookup}' in LabValue '{lab_value_name}'. Falling back to general range if available."
            ));
        }
        let gender_display = if gender_name.is_empty() {
            "None"
        } else {
            gender_name
        };
        if gender_display == lookup {
            context.push(format!("gender: {gender_display}"));
        } else {
            context.push(format!(
                "gender: {gender_display} (lookup attempted for: {lookup})"
            ));
        }
    }

    if age_dependent {
        warnings.push(format!(
            "Age dependent normal range not implemented yet for LabValue '{lab_value_name}'. Age: {age}."
        ));
        context.push(format!("age: {age}"));
    }
    if special_case {
        warnings.push(format!(
            "Special case normal range not implemented yet for LabValue '{lab_value_name}'."
        ));
    }
    if bounds.0.is_none() && bounds.1.is_some() {
        let context = if context.is_empty() {
            " (general context).".to_owned()
        } else {
            format!(" with context ({}).", context.join(", "))
        };
        warnings.push(format!(
            "Could not determine a 'min' normal range for LabValue '{lab_value_name}'{context} Check LabValue's default_normal_range definition."
        ));
    }

    (bounds, warnings)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normal_bounds_choose_a_gender_band_then_fill_missing_sides_independently() {
        assert_eq!(
            resolve_lab_normal_range(
                "example",
                "None",
                "female",
                (true, false, false),
                (
                    (Some(1.0), Some(5.0)),
                    Some((Some(2.0), Some(4.0))),
                    Some((Some(3.0), None)),
                    None,
                ),
            ),
            ((Some(3.0), Some(5.0)), Vec::<String>::new()),
        );
    }
}
