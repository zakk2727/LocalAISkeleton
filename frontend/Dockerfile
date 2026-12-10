# Build Stage
FROM node:24-alpine
WORKDIR /app

# Cache dependencies separately from source code
COPY package*.json ./
RUN npm install

# Copy source and build production bundle
COPY . .
#RUN npm run build

# Production Stage
#FROM nginx:alpine

# Copy Vite build output
#COPY --from=build /app/dist /usr/share/nginx/html

# Configure Nginx on port 3001 with SPA routing + SSE streaming proxy to llama-cpp-server
#RUN printf 'server {\n\
#    listen 3001;\n\
#    server_name localhost;\n\
#    root /usr/share/nginx/html;\n\
#    index index.html;\n\
#\n\
#    location / {\n\
#        try_files $uri $uri/ /index.html;\n\
#    }\n\
#\n\
    # Proxy OpenAI-compatible endpoints (/v1/chat/completions, /v1/models, etc.)\n\
#    location /v1/ {\n\
#        proxy_pass http://llama-cpp-server:8080/v1/;\n\
#        proxy_http_version 1.1;\n\
#        proxy_set_header Host $host;\n\
#        proxy_set_header Connection "";\n\
#        proxy_buffering off;\n\
#        proxy_cache off;\n\
#        proxy_read_timeout 300s;\n\
#    }\n\
#}\n' > /etc/nginx/conf.d/default.conf

EXPOSE 3001

CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]

#CMD ["nginx", "-g", "daemon off;"]

# Build Stage
#FROM node:22-alpine AS build
#WORKDIR /app
#COPY package.json .
#RUN npm install
#COPY . .
#RUN npm run build

# Production Stage
#FROM nginx:alpine
#COPY --from=build /app/dist /usr/share/nginx/html
#EXPOSE 3001
#CMD ["nginx", "-g", "daemon off;"]
