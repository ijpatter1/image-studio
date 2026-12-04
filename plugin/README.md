# image-studio skills

Skills for image-studio, a Claude desktop extension that makes and edits images through image models on Replicate.

## Use it

Install the image-studio extension from https://github.com/ijpatter1/image-studio/releases first, then add this plugin. Say "set up image-studio" to connect your Replicate account and set up a project for what you are making. During image work, the workflows skill gives Claude the order of work: a round of images, checking them at full size, a review page for your picks, then crops and upscales. Say "check image-studio" when something stops working or to see whether a newer version exists.

## Data

The skills themselves send nothing anywhere. The extension sends your prompts and the reference images you choose to Replicate, which runs the models and bills your account. The check skill reads the latest release from the GitHub API.
