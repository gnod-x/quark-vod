use serde::{Deserialize, Serialize};

/// Wire shape only. The execution engine still has to authorize the choice.
#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
#[cfg_attr(test, derive(schemars::JsonSchema))]
#[serde(deny_unknown_fields)]
pub struct PlaybackIntent {
    pub operation_id: String,
    pub choice_ref: String,
}

#[cfg(test)]
mod tests {
    use super::PlaybackIntent;
    use serde_json::Value;

    #[test]
    fn selection_round_trips_without_substituting_the_first_choice() {
        let sample: Value = serde_json::from_str(include_str!(
            "../../../../contracts/fixtures/v1/selection.json"
        ))
        .unwrap();
        let intent: PlaybackIntent = serde_json::from_value(sample["intent"].clone()).unwrap();
        assert_eq!(intent.choice_ref, sample["page"]["choices"][1]["choice_ref"]);
        assert_eq!(serde_json::to_value(intent).unwrap(), sample["intent"]);

        let mut unexpected = sample["intent"].clone();
        unexpected["fid"] = Value::from("not-a-choice");
        assert!(serde_json::from_value::<PlaybackIntent>(unexpected).is_err());
    }

    #[test]
    fn intent_schema_matches_the_wire_model() {
        let schema: Value = serde_json::from_str(include_str!(
            "../../../../contracts/schemas/v1/playback-intent.schema.json"
        ))
        .unwrap();
        let model = schemars::schema_for!(PlaybackIntent);
        assert_eq!(serde_json::to_value(model).unwrap(), schema);
    }
}
