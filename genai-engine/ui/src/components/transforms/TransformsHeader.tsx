import AddIcon from "@mui/icons-material/Add";
import { Box, Button, Typography } from "@mui/material";

interface TransformsHeaderProps {
  onCreateTransform: () => void;
}

const TransformsHeader: React.FC<TransformsHeaderProps> = ({ onCreateTransform }) => {
  return (
    <Box
      sx={(theme) => ({
        px: 3,
        pt: 3,
        pb: 2,
        borderBottom: 1,
        borderColor: theme.palette.divider,
        backgroundColor: theme.palette.background.paper,
      })}
    >
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
        }}
      >
        <Box>
          <Typography
            variant="h5"
            sx={(theme) => ({
              fontWeight: "bold",
              color: theme.palette.text.primary,
            })}
          >
            Transforms
          </Typography>
          <Typography
            variant="body2"
            sx={(theme) => ({
              color: theme.palette.text.secondary,
            })}
          >
            Manage reusable data extraction transforms for this task
          </Typography>
        </Box>
        <Button variant="contained" startIcon={<AddIcon />} onClick={onCreateTransform}>
          Transform
        </Button>
      </Box>
    </Box>
  );
};

export default TransformsHeader;
