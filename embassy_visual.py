
import json
import networkx as nx
import plotly.graph_objects as go

# THIS IS THE OLD VERSION OF THE FILE embassy_visual.py THAT USES PLOTLY TO VISUALIZE THE EMBASSY DATA. 
# IT LOADS EMBASSY DATA FROM A JSON FILE AND CREATES AN INTERACTIVE GRAPH
# THIS VERSION IS KEPT FOR REFERENCE PURPOSES ONLY.
# USE embassy_dash.py FOR THE CLEANER VERSION

# Load data
with open("embassy_data.json", "r", encoding="utf-8") as f:
    embassy_data = json.load(f)

region_name = input("Enter a region name: ").strip()

if region_name not in embassy_data:
    print(f"Region '{region_name}' not found in data.")
    exit()

# Build subgraph for the selected region and its embassies
G = nx.Graph()
G.add_node(region_name)
for embassy in embassy_data[region_name]:
    G.add_node(embassy)
    G.add_edge(region_name, embassy)

pos = nx.spring_layout(G, k=0.15, iterations=20)

# Build plotly scatter
x_nodes = [pos[n][0] for n in G.nodes()]
y_nodes = [pos[n][1] for n in G.nodes()]
text_nodes = [f"{n}<br>Embassies: {len(embassy_data.get(n, []))}" for n in G.nodes()]

edge_x, edge_y = [], []
for edge in G.edges():
    x0, y0 = pos[edge[0]]
    x1, y1 = pos[edge[1]]
    edge_x += [x0, x1, None]
    edge_y += [y0, y1, None]

fig = go.Figure()

# Add edges
fig.add_trace(go.Scatter(
    x=edge_x, y=edge_y,
    mode='lines',
    line=dict(width=0.5, color='lightgray'),
    hoverinfo='none'
))

# Add nodes
fig.add_trace(go.Scatter(
    x=x_nodes, y=y_nodes,
    mode='markers',
    marker=dict(size=8, color=['orange' if n == region_name else 'skyblue' for n in G.nodes()]),
    text=text_nodes,
    hoverinfo='text'
))

fig.update_layout(
    title=f"NationStates Embassy Network for '{region_name}'",
    showlegend=False,
    hovermode='closest'
)

fig.show()
