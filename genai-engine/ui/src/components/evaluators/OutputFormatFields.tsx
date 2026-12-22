import AddIcon from "@mui/icons-material/Add";
import DeleteIcon from "@mui/icons-material/Delete";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControl from "@mui/material/FormControl";
import FormControlLabel from "@mui/material/FormControlLabel";
import FormLabel from "@mui/material/FormLabel";
import IconButton from "@mui/material/IconButton";
import MenuItem from "@mui/material/MenuItem";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { defaultOutputFormat, MAX_SCORE_LEVELS, MIN_SCORE_LEVELS, outputFormatError, type OutputFormat, type OutputFormatType } from "./outputFormat";

import type { ChoiceOption } from "@/lib/api-client/api-client";

const TYPE_LABELS: Record<OutputFormatType, string> = {
  binary: "Yes / no",
  choice: "Choice",
  score: "Score",
};

const TYPE_HINTS: Record<OutputFormatType, string> = {
  binary: "The judge gives the probability that the answer to your instructions is yes. It passes at or above the threshold.",
  choice: "The judge picks one option. Mark which options pass.",
  score: "The judge places the answer on your levels, lowest first, scoring 0 for the first level. It passes at or above the threshold.",
};

interface OutputFormatFieldsProps {
  value: OutputFormat;
  onChange: (value: OutputFormat) => void;
  disabled?: boolean;
}

const OutputFormatFields = ({ value, onChange, disabled = false }: OutputFormatFieldsProps) => {
  const error = outputFormatError(value);

  const updateOption = (index: number, patch: Partial<ChoiceOption>) => {
    if (value.type !== "choice") return;
    onChange({ ...value, options: value.options.map((option, i) => (i === index ? { ...option, ...patch } : option)) });
  };

  const updateLevel = (index: number, level: string) => {
    if (value.type !== "score") return;
    onChange({ ...value, levels: value.levels.map((current, i) => (i === index ? level : current)) });
  };

  return (
    <FormControl fullWidth>
      <FormLabel>
        <Typography variant="body2" sx={{ mb: 1, fontWeight: 500 }}>
          Verdict
        </Typography>
      </FormLabel>
      <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
        <TextField
          select
          size="small"
          label="Verdict type"
          value={value.type}
          onChange={(e) => onChange(defaultOutputFormat(e.target.value as OutputFormatType))}
          disabled={disabled}
          helperText={TYPE_HINTS[value.type]}
          sx={{ backgroundColor: "background.paper" }}
        >
          {(Object.keys(TYPE_LABELS) as OutputFormatType[]).map((type) => (
            <MenuItem key={type} value={type}>
              {TYPE_LABELS[type]}
            </MenuItem>
          ))}
        </TextField>

        {value.type === "binary" && (
          <TextField
            size="small"
            type="number"
            label="Pass threshold"
            value={value.pass_threshold ?? ""}
            onChange={(e) => onChange({ ...value, pass_threshold: e.target.value === "" ? null : Number(e.target.value) })}
            disabled={disabled}
            slotProps={{ htmlInput: { min: 0, max: 1, step: 0.05 } }}
            sx={{ backgroundColor: "background.paper", maxWidth: 200 }}
          />
        )}

        {value.type === "choice" && (
          <>
            {value.options.map((option, index) => (
              <Box key={index} sx={{ display: "flex", gap: 1, alignItems: "center" }}>
                <TextField
                  size="small"
                  label="Name"
                  value={option.name}
                  onChange={(e) => updateOption(index, { name: e.target.value })}
                  disabled={disabled}
                  sx={{ backgroundColor: "background.paper", width: 180 }}
                />
                <TextField
                  size="small"
                  label="When to pick it"
                  value={option.description}
                  onChange={(e) => updateOption(index, { description: e.target.value })}
                  disabled={disabled}
                  fullWidth
                  sx={{ backgroundColor: "background.paper" }}
                />
                <FormControlLabel
                  label="Passes"
                  control={
                    <Checkbox checked={option.passes} onChange={(e) => updateOption(index, { passes: e.target.checked })} disabled={disabled} />
                  }
                />
                <IconButton
                  aria-label={`Remove option ${index + 1}`}
                  onClick={() => onChange({ ...value, options: value.options.filter((_, i) => i !== index) })}
                  disabled={disabled || value.options.length <= 2}
                >
                  <DeleteIcon fontSize="small" />
                </IconButton>
              </Box>
            ))}
            <Box>
              <Button
                variant="text"
                startIcon={<AddIcon />}
                onClick={() => onChange({ ...value, options: [...value.options, { name: "", description: "", passes: false }] })}
                disabled={disabled}
              >
                Add option
              </Button>
            </Box>
          </>
        )}

        {value.type === "score" && (
          <>
            {value.levels.map((level, index) => (
              <Box key={index} sx={{ display: "flex", gap: 1, alignItems: "center" }}>
                <TextField
                  size="small"
                  label={`Level ${index}`}
                  value={level}
                  onChange={(e) => updateLevel(index, e.target.value)}
                  disabled={disabled}
                  fullWidth
                  sx={{ backgroundColor: "background.paper" }}
                />
                <IconButton
                  aria-label={`Remove level ${index}`}
                  onClick={() => onChange({ ...value, levels: value.levels.filter((_, i) => i !== index) })}
                  disabled={disabled || value.levels.length <= MIN_SCORE_LEVELS}
                >
                  <DeleteIcon fontSize="small" />
                </IconButton>
              </Box>
            ))}
            <Box sx={{ display: "flex", gap: 2, alignItems: "center" }}>
              <Button
                variant="text"
                startIcon={<AddIcon />}
                onClick={() => onChange({ ...value, levels: [...value.levels, ""] })}
                disabled={disabled || value.levels.length >= MAX_SCORE_LEVELS}
              >
                Add level
              </Button>
              <TextField
                size="small"
                type="number"
                label="Pass threshold"
                // NaN while the field is empty: outputFormatError rejects it, where 0 would pass everything.
                value={Number.isNaN(value.pass_threshold) ? "" : value.pass_threshold}
                onChange={(e) => onChange({ ...value, pass_threshold: e.target.value === "" ? NaN : Number(e.target.value) })}
                disabled={disabled}
                slotProps={{ htmlInput: { min: 0, max: value.levels.length - 1, step: 0.5 } }}
                sx={{ backgroundColor: "background.paper", width: 200 }}
              />
            </Box>
          </>
        )}

        {error && <Alert severity="warning">{error}</Alert>}
      </Box>
    </FormControl>
  );
};

export default OutputFormatFields;
