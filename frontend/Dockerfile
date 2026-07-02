FROM node:18-slim

WORKDIR /app

# Optional private npm registry (e.g. an internal mirror). Empty = use default registry.
ARG NPM_REGISTRY=""

# Copy package files
COPY package*.json ./

# Install dependencies
RUN if [ -n "$NPM_REGISTRY" ]; then npm config set registry "$NPM_REGISTRY"; fi && npm install

# Copy application code
COPY . .

# Expose port
EXPOSE 3000

# Run the development server
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
