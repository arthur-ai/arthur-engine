import ArrowBackIcon from "@mui/icons-material/ArrowBack";
import ArrowForwardIcon from "@mui/icons-material/ArrowForward";
import BoltIcon from "@mui/icons-material/Bolt";
import { Box, Button, Chip, FormControl, FormHelperText, FormLabel, Stack, Typography } from "@mui/material";

import { ATTRIBUTION_OPTIONS, COMPETITOR_OPTIONS } from "../../../onboarding-options";
import { withForm } from "../../hooks/form";
import { OtherSpecifyField } from "../../other-specify-field";
import { chipSx, fieldErrorMessage, sectionLabelSx } from "../../styles";
import { STEP_HEADINGS } from "../options";
import { discoverySchema, wizardFormOpts } from "../schema";

export const TryItOutFormWizardDiscoveryStep = withForm({
  ...wizardFormOpts,
  props: {
    onBack: () => {},
    onAdvance: () => {},
    onInvalid: () => {},
    isSubmitting: false,
  },
  render: function Render({ form, onBack, onAdvance, onInvalid, isSubmitting }) {
    const heading = STEP_HEADINGS[2];

    return (
      <form.FormGroup name="discovery" validators={{ onDynamic: discoverySchema }} onGroupSubmit={onAdvance} onGroupSubmitInvalid={onInvalid}>
        {(formGroup) => (
          <Box
            component="form"
            onSubmit={(e) => {
              e.preventDefault();
              e.stopPropagation();
              void formGroup.handleSubmit();
            }}
          >
            <Stack spacing={2.25}>
              <Box>
                <Typography
                  component="h2"
                  sx={(theme) => ({ fontSize: 18, fontWeight: 700, color: theme.palette.text.primary, lineHeight: 1.3, mb: 0.5 })}
                >
                  {heading.title}
                </Typography>
                <Typography sx={(theme) => ({ fontSize: 13, color: theme.palette.text.secondary, lineHeight: 1.5 })}>{heading.subtitle}</Typography>
              </Box>

              <form.AppField name="discovery.competitors">
                {(field) => {
                  const value = field.state.value;
                  const errorMessage = fieldErrorMessage(field);
                  const toggle = (id: string) => {
                    const opt = COMPETITOR_OPTIONS.find((o) => o.id === id);
                    if (!opt) return;
                    if (opt.exclusive) {
                      field.handleChange(value.includes(id) ? [] : [id]);
                      return;
                    }
                    const next = value.includes(id) ? value.filter((x) => x !== id) : [...value, id];
                    field.handleChange(
                      next.filter((x) => {
                        const o = COMPETITOR_OPTIONS.find((c) => c.id === x);
                        return !o?.exclusive;
                      })
                    );
                  };
                  return (
                    <FormControl error={!!errorMessage} component="fieldset" sx={{ width: "100%" }}>
                      <Stack
                        direction="row"
                        spacing={1}
                        sx={{
                          alignItems: "baseline",
                          mb: 1,
                        }}
                      >
                        <FormLabel component="legend" sx={sectionLabelSx}>
                          Have you used any of these tools before?
                        </FormLabel>
                        <Typography sx={(theme) => ({ fontSize: 11, fontWeight: 400, color: theme.palette.text.secondary })}>
                          Select all that apply
                        </Typography>
                      </Stack>
                      <Stack direction="row" sx={{ flexWrap: "wrap", gap: 1 }}>
                        {COMPETITOR_OPTIONS.map((opt) => {
                          const on = value.includes(opt.id);
                          return <Chip key={opt.id} label={opt.label} clickable onClick={() => toggle(opt.id)} variant="outlined" sx={chipSx(on)} />;
                        })}
                      </Stack>
                      {errorMessage && <FormHelperText sx={{ mx: 0, mt: 0.75, fontSize: 12, fontWeight: 500 }}>{errorMessage}</FormHelperText>}
                    </FormControl>
                  );
                }}
              </form.AppField>

              <form.Subscribe selector={(s) => s.values.discovery.competitors.includes("other")}>
                {(show) =>
                  show ? (
                    <form.AppField name="discovery.competitorOther">
                      {(field) => <OtherSpecifyField field={field} placeholder="Which other tool(s)?" />}
                    </form.AppField>
                  ) : null
                }
              </form.Subscribe>

              <form.AppField name="discovery.attribution">
                {(field) => {
                  const errorMessage = fieldErrorMessage(field);
                  return (
                    <FormControl error={!!errorMessage} component="fieldset" sx={{ width: "100%" }}>
                      <FormLabel component="legend" sx={[sectionLabelSx, { mb: 1 }]}>
                        How did you hear about Arthur?
                      </FormLabel>
                      <Stack direction="row" sx={{ flexWrap: "wrap", gap: 1 }}>
                        {ATTRIBUTION_OPTIONS.map((opt) => {
                          const on = field.state.value === opt.id;
                          return (
                            <Chip
                              key={opt.id}
                              label={opt.label}
                              clickable
                              onClick={() => field.handleChange(opt.id)}
                              variant="outlined"
                              sx={chipSx(on)}
                            />
                          );
                        })}
                      </Stack>
                      {errorMessage && <FormHelperText sx={{ mx: 0, mt: 0.75, fontSize: 12, fontWeight: 500 }}>{errorMessage}</FormHelperText>}
                    </FormControl>
                  );
                }}
              </form.AppField>

              <form.Subscribe selector={(s) => s.values.discovery.attribution === "other"}>
                {(show) =>
                  show ? (
                    <form.AppField name="discovery.attributionOther">
                      {(field) => <OtherSpecifyField field={field} placeholder="Please specify…" />}
                    </form.AppField>
                  ) : null
                }
              </form.Subscribe>

              <Stack direction="row" spacing={1.5} sx={{ mt: 0.5 }}>
                <Button
                  type="button"
                  onClick={onBack}
                  variant="text"
                  startIcon={<ArrowBackIcon sx={{ fontSize: 16 }} />}
                  sx={(theme) => ({ textTransform: "none", fontSize: 14, fontWeight: 500, color: theme.palette.text.secondary })}
                >
                  Back
                </Button>
                <Box sx={{ flex: 1 }} />
                <form.Subscribe selector={(s) => discoverySchema.safeParse(s.values.discovery).success}>
                  {(isValid) => (
                    <Button
                      type="submit"
                      variant="contained"
                      color="primary"
                      size="large"
                      disabled={isSubmitting || !isValid}
                      disableElevation
                      endIcon={<ArrowForwardIcon sx={{ fontSize: 16 }} />}
                      sx={(theme) => ({ textTransform: "none", fontSize: 15, fontWeight: 600, borderRadius: theme.radius.card, px: 3 })}
                    >
                      Start the demo
                    </Button>
                  )}
                </form.Subscribe>
              </Stack>

              <Stack
                direction="row"
                spacing={1}
                sx={{
                  alignItems: "center",
                  mt: 0.25,
                }}
              >
                <BoltIcon sx={(theme) => ({ fontSize: 14, color: theme.palette.secondary.main })} />
                <Typography sx={(theme) => ({ fontSize: 12, color: theme.palette.text.secondary })}>
                  Your demo task is yours alone. The API key is scoped to it.
                </Typography>
              </Stack>
            </Stack>
          </Box>
        )}
      </form.FormGroup>
    );
  },
});
